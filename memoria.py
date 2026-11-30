"""Memoria delle riunioni: ricerca nell'archivio, domande all'AI, azioni con promemoria.

- search(): cerca parole in tutte le trascrizioni (verbale rifinito, o la diretta se non c'è)
  e nei verbali dell'AI; ignora maiuscole e accenti. Ogni risultato porta al punto esatto.
- ask(): sceglie i tratti più pertinenti di tutte le riunioni (punteggio BM25), li passa al
  modello di Ollama e torna la risposta con le fonti numerate [1], [2]… cliccabili.
- actions(): le azioni dei verbali AI di tutte le riunioni, con lo stato «fatta» salvato a parte
  (azioni.json), e due promemoria di sistema: il giorno prima/della scadenza e il lunedì.
Solo libreria standard: si prova anche da WSL."""
import hashlib
import json
import math
import re
import subprocess
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

import llm

# ------------------------------------------------------------------ lettura dell'archivio
_cache = {}


def _load(path):
    """JSON con cache sulla data di modifica: la ricerca rilegge l'archivio a ogni tasto."""
    p = Path(path)
    try:
        mt = p.stat().st_mtime
    except OSError:
        return None
    hit = _cache.get(str(p))
    if hit and hit[0] == mt:
        return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    _cache[str(p)] = (mt, data)
    return data


def norm(s):
    s = unicodedata.normalize("NFKD", str(s or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def _when(job):
    return datetime.fromtimestamp(job.get("added") or time.time())


def segments(job):
    """Le battute di una riunione: [{t, speaker, text, src}]. Verbale rifinito se c'è, se no la diretta."""
    if job.get("dir"):
        doc = _load(Path(job["dir"]) / "trascrizione.json")
        if doc and doc.get("paragraphs"):
            return [{"t": p["start"], "speaker": p.get("speaker", ""), "text": p.get("text", ""), "src": "verbale"}
                    for p in doc["paragraphs"]]
    if job.get("session"):
        live = _load(Path(job["session"]) / "diretta.json")
        if live:
            return [{"t": ln["t"], "speaker": ln.get("name", ""), "text": ln.get("text", ""), "src": "live"}
                    for ln in live.get("lines", []) if ln.get("text")]
    return []


def minutes_of(job):
    if job.get("dir"):
        return _load(Path(job["dir"]) / "verbale_ai.json")
    return None


def _minutes_lines(m):
    """Il verbale AI come righe di testo (per cercarlo e per darlo all'AI)."""
    out = []
    if m.get("sintesi"):
        out.append(("Sintesi", m["sintesi"]))
    for pt in m.get("punti") or []:
        out.append((pt.get("titolo", ""), "; ".join(pt.get("dettagli") or [])))
    for d in m.get("decisioni") or []:
        out.append(("Decisione", d))
    for a in m.get("azioni") or []:
        out.append(("Azione", f"{a.get('chi', '')}: {a.get('cosa', '')}" + (f" (entro {a['entro']})" if a.get("entro") else "")))
    return out


# ------------------------------------------------------------------ 1. ricerca
def search(jobs, query, limit_per_job=30, limit=200):
    words = [w for w in norm(query).split() if w]
    if not words:
        return []
    out, total = [], 0
    for job in jobs:
        hits = []
        title_hit = all(w in norm(job.get("title")) for w in words)
        for s in segments(job):
            n = norm(s["speaker"] + " " + s["text"])
            if all(w in n for w in words):
                hits.append({"t": s["t"], "speaker": s["speaker"], "text": s["text"], "src": s["src"]})
        for head, text in _minutes_lines(minutes_of(job) or {}):
            if all(w in norm(head + " " + text) for w in words):
                hits.append({"t": None, "speaker": head, "text": text, "src": "ai"})
        if hits or title_hit:
            total += len(hits)
            out.append({"id": job["id"], "title": job.get("title", ""), "added": job.get("added"),
                        "count": len(hits), "hits": hits[:limit_per_job]})
        if total >= limit:
            break
    return out


# ------------------------------------------------------------------ 2. domande
_WORD = re.compile(r"[^\W_]{2,}")
STOP = set(norm("""il lo la i gli le un una di da in con su per tra fra a e o ma che chi cosa come quando dove
perché non si ci ne è sono era abbiamo avevamo hanno ha ho del della dei delle al alla nel nella sul sulla
the a an of to in on for and or but what who when where why how did do does is are was were we they with
le la les des un une et ou que qui quoi est sont der die das und oder was wer wie wann ist sind""").split())


def _tokens(text):
    return [w for w in _WORD.findall(norm(text)) if w not in STOP]


def chunks(jobs, size=140):
    """Tratti di ~size parole per riunione, più il verbale AI come un tratto a sé."""
    out = []
    for job in jobs:
        day = _when(job).strftime("%d/%m/%Y")
        buf, start, n = [], None, 0
        for s in segments(job):
            if start is None:
                start = s["t"]
            buf.append(f"{s['speaker']}: {s['text']}")
            n += len(s["text"].split())
            if n >= size:
                out.append({"id": job["id"], "title": job.get("title", ""), "day": day, "t": start,
                            "text": "\n".join(buf)})
                buf, start, n = [], None, 0
        if buf:
            out.append({"id": job["id"], "title": job.get("title", ""), "day": day, "t": start, "text": "\n".join(buf)})
        m = minutes_of(job)
        if m:
            out.append({"id": job["id"], "title": job.get("title", ""), "day": day, "t": None,
                        "text": "VERBALE AI\n" + "\n".join(f"{h}: {t}" for h, t in _minutes_lines(m))})
    return out


def rank(chunks_, question, k=10):
    """BM25 semplice. Il verbale AI ha un piccolo vantaggio: è già un riassunto."""
    q = set(_tokens(question))
    if not q or not chunks_:
        return []
    docs = [_tokens(c["text"] + " " + c["title"]) for c in chunks_]
    avg = sum(map(len, docs)) / len(docs) or 1
    df = {w: sum(1 for d in docs if w in d) for w in q}
    scored = []
    for c, d in zip(chunks_, docs):
        tf = {}
        for w in d:
            if w in q:
                tf[w] = tf.get(w, 0) + 1
        s = sum(math.log(1 + (len(docs) - df[w] + 0.5) / (df[w] + 0.5)) * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(d) / avg))
                for w, f in tf.items())
        if c["t"] is None:
            s *= 1.3
        if s > 0:
            scored.append((s, c))
    scored.sort(key=lambda x: -x[0])
    return [c for _, c in scored[:k]]


ASK_SYSTEM = """Rispondi a domande sulle riunioni di lavoro dell'utente usando SOLO i tratti di trascrizione forniti (trascrizione automatica: può contenere errori).
Ogni tratto ha un numero tra parentesi quadre. Dopo ogni affermazione cita il tratto da cui viene, così: [2] o [1][4].
Se i tratti non bastano per rispondere, dillo chiaramente e non inventare. Indica le date delle riunioni quando aiutano.
Rispondi nella lingua della domanda, in modo breve e concreto (al massimo 8 frasi o un breve elenco)."""


def ask(jobs, question, model, url=llm.DEFAULT_URL, cpu=False, stop_ev=None, keep_alive=0,
        on_sources=None, on_delta=None):
    """Ritorna {"answer", "sources": [{n, id, title, day, t}]}. on_sources e on_delta servono
    a mostrare le fonti subito e la risposta mentre viene scritta."""
    picked = rank(chunks(jobs), question)
    if not picked:
        return {"answer": "", "sources": [], "empty": True}
    sources = [{"n": i, "id": c["id"], "title": c["title"], "day": c["day"], "t": c["t"]}
               for i, c in enumerate(picked, 1)]
    if on_sources:
        on_sources(sources)
    ctx = []
    for i, c in enumerate(picked, 1):
        at = f", minuto {int(c['t']) // 60}" if c["t"] is not None else ""
        ctx.append(f"[{i}] Riunione «{c['title']}» del {c['day']}{at}\n{c['text']}")
    user = "TRATTI:\n\n" + "\n\n".join(ctx) + f"\n\nDOMANDA: {question}"
    opts = {"temperature": 0.2, "num_ctx": llm._ctx_for(user)}
    if cpu:
        opts["num_gpu"] = 0
    answer = llm.chat([{"role": "system", "content": ASK_SYSTEM}, {"role": "user", "content": user}], model, url,
                      options=opts, stop_ev=stop_ev, keep_alive=keep_alive, on_delta=on_delta)
    answer = re.sub(r"<think>.*?</think>", "", answer, flags=re.S).strip()
    return {"answer": answer, "sources": sources}


# ------------------------------------------------------------------ 3. azioni
def action_key(job_id, a):
    return hashlib.sha1(f"{job_id}|{norm(a.get('chi'))}|{norm(a.get('cosa'))}".encode()).hexdigest()[:12]


def _due(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def actions(jobs, state, today=None):
    """Tutte le azioni dei verbali AI. state: {key: {"done": bool, ...}} (da azioni.json).
    Ogni azione: {key, chi, cosa, entro, done, when ('scaduta'|'oggi'|'settimana'|'poi'|'senza data'), id, title, day}."""
    today = today or date.today()
    out = []
    for job in jobs:
        m = minutes_of(job)
        for a in (m or {}).get("azioni") or []:
            if not (a.get("cosa") or "").strip():
                continue
            k = action_key(job["id"], a)
            due = _due(a.get("entro"))
            if due is None:
                when = "senza data"
            elif due < today:
                when = "scaduta"
            elif due == today:
                when = "oggi"
            elif due <= today + timedelta(days=7):
                when = "settimana"
            else:
                when = "poi"
            out.append({"key": k, "chi": (a.get("chi") or "").strip() or "?", "cosa": a["cosa"].strip(),
                        "entro": due.isoformat() if due else "", "done": bool(state.get(k, {}).get("done")),
                        "when": when, "id": job["id"], "title": job.get("title", ""),
                        "day": _when(job).strftime("%d/%m/%Y")})
    order = {"scaduta": 0, "oggi": 1, "settimana": 2, "poi": 3, "senza data": 4}
    out.sort(key=lambda a: (a["done"], order[a["when"]], a["entro"] or "9999"))
    return out


def due_reminders(acts, state, me=None, today=None):
    """Promemoria da mandare adesso. Ritorna (lista di (titolo, testo, chiave_di_invio), stato aggiornato).
    - per ogni azione aperta: il giorno prima e il giorno della scadenza (una volta ciascuno);
    - il lunedì (una volta): quante azioni aperte, quante scadute.
    Se `me` è impostato, solo le azioni di quella persona (o di gruppo: «tutti», «team»…)."""
    today = today or date.today()
    sent = state.setdefault("_sent", {})
    out = []
    mine = [a for a in acts if not a["done"] and (not me or _is_mine(a["chi"], me))]
    for a in mine:
        if not a["entro"]:
            continue
        due = date.fromisoformat(a["entro"])
        for label, day in (("domani", due - timedelta(days=1)), ("oggi", due)):
            key = f"{a['key']}:{label}"
            if day == today and key not in sent:
                out.append((f"Scade {label}: {a['cosa'][:60]}", f"{a['chi']} · dalla riunione «{a['title']}» del {a['day']}", key))
        if due < today and f"{a['key']}:scaduta" not in sent:
            out.append((f"Scaduta: {a['cosa'][:60]}", f"{a['chi']} · entro {due.strftime('%d/%m')} · «{a['title']}»",
                        f"{a['key']}:scaduta"))
    week = f"week:{today.isocalendar()[0]}-{today.isocalendar()[1]}"
    if today.weekday() == 0 and mine and week not in sent:
        late = sum(1 for a in mine if a["when"] == "scaduta")
        out.append((f"Azioni aperte: {len(mine)}", (f"{late} scadute. " if late else "") + "Le trovi in Sonorus → Azioni.", week))
    for _, _, k in out:
        sent[k] = today.isoformat()
    return out, state


def _is_mine(chi, me):
    c = norm(chi)
    return norm(me).split()[0] in c or any(w in c for w in ("tutti", "team", "everyone", "all", "gruppo"))


# ------------------------------------------------------------------ 4. dalla volta scorsa
GENERIC = set(norm("""call riunione meeting incontro punto sync allineamento avanzamento aggiornamento kickoff
settimanale weekly mensile review stato progetto con del della di la il e the and""").split())


def _title_words(t):
    return {w for w in _WORD.findall(norm(t)) if w not in GENERIC and len(w) >= 2}


def related(jobs, project_id="", title="", exclude=None, project_name=""):
    """Le riunioni passate collegate a una nuova: stesso progetto di Passaporta, oppure titolo con una
    parola distintiva in comune con il titolo o con il nome del progetto («ADAPT AI · call» ↔ «ADAPT AI · demo»).
    Una riunione assegnata a un altro progetto non conta. Più recenti prima."""
    tw = _title_words(title) | _title_words(project_name)
    out = []
    for j in jobs:
        if j.get("id") == exclude:
            continue
        if project_id and j.get("project_id"):
            if j["project_id"] == project_id:
                out.append(j)
        elif tw and tw & _title_words(j.get("title")):
            out.append(j)
    return sorted(out, key=lambda j: -(j.get("added") or 0))


def previous(jobs, state, project_id="", title="", exclude=None, today=None, project_name=""):
    """Per il riquadro «Dalla volta scorsa»: sintesi e decisioni dell'ultima riunione collegata
    che ha un verbale AI, e le azioni ancora aperte di tutte quelle collegate."""
    rel = related(jobs, project_id, title, exclude, project_name)
    if not rel:
        return None
    last = None
    for j in rel:
        m = minutes_of(j)
        if m:
            last = {"id": j["id"], "title": j.get("title", ""), "day": _when(j).strftime("%d/%m/%Y"),
                    "sintesi": m.get("sintesi", ""), "decisioni": (m.get("decisioni") or [])[:4]}
            break
    open_ = [a for a in actions(rel, state, today) if not a["done"]]
    if not last and not open_:
        return None
    return {"by": "progetto" if project_id else "titolo", "count": len(rel), "last": last, "actions": open_[:12],
            "more": max(0, len(open_) - 12)}


def notify(title, text):
    """Notifica di sistema, senza dipendenze. Torna True se è partita."""
    try:
        if sys.platform == "win32":
            ps = (
                "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
                "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                "$n=$t.GetElementsByTagName('text');$n.Item(0).AppendChild($t.CreateTextNode($env:S_T))|Out-Null;"
                "$n.Item(1).AppendChild($t.CreateTextNode($env:S_B))|Out-Null;"
                "$a='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
                "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($a).Show("
                "[Windows.UI.Notifications.ToastNotification]::new($t))")
            import os
            env = {**os.environ, "S_T": "Sonorus · " + title, "S_B": text}
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env, timeout=20,
                           creationflags=0x08000000, capture_output=True)
        elif sys.platform == "darwin":
            subprocess.run(["osascript", "-e", "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                            "Sonorus · " + title, text], timeout=10, capture_output=True)
        else:
            subprocess.run(["notify-send", "Sonorus · " + title, text], timeout=10, capture_output=True)
        return True
    except Exception:  # noqa: BLE001
        return False
