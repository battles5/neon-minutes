"""Autotest multipiattaforma (CI su Windows, macOS, Linux): moduli, unione diretta/verbale, valutazione,
modello Whisper minuscolo sulla CPU. Dati sintetici, niente audio né riunioni vere."""
import json
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
import numpy as np  # noqa: E402

import engine  # noqa: E402
import evalkit  # noqa: E402
import llm  # noqa: E402,F401
import memoria  # noqa: E402
import merge  # noqa: E402
import passaporta  # noqa: E402,F401
import teams  # noqa: E402,F401


def check(cond, what):
    print(("ok  " if cond else "NO  ") + what, flush=True)
    if not cond:
        sys.exit(1)


d = Path(tempfile.mkdtemp())
(d / "registrazione").mkdir()
live = {"title": "Test", "started": "2026-01-01T10:00:00", "names": {"me": "Anna", "others": "Altri"}, "lines": [
    {"src": "others", "t": 0.0, "dur": 4.0, "text": "Oggi parliamo del sensore ToF e del biodigestore.", "words": []},
    {"src": "others", "t": 20.0, "dur": 6.0, "text": "Questo tratto il verbale rifinito lo ha saltato del tutto purtroppo.", "words": []},
    {"src": "me", "t": 30.0, "dur": 3.0, "text": "Perfetto, preparo io il dataset.", "words": []}]}
(d / "diretta.json").write_text(json.dumps(live), encoding="utf-8")
para = lambda s, e, sp, txt: {"start": s, "end": e, "speaker": sp, "clusters": ["S1"], "text": txt,  # noqa: E731
                              "words": [{"start": s + i * .5, "end": s + i * .5 + .4, "text": " " + w, "p": .9} for i, w in enumerate(txt.split())]}
doc = {"meta": {}, "paragraphs": [para(0, 4, "Speaker 1", "Oggi parliamo del sensore top e del biodigestore."),
                                  para(30, 33, "Speaker 2", "Perfetto, preparo io il dataset."),
                                  para(40, 41, "Speaker 1", "Grazie a tutti.")]}
(d / "registrazione" / "trascrizione.json").write_text(json.dumps(doc), encoding="utf-8")
(d / "registrazione" / "trascrizione.md").write_text("# t\n\n## Trascrizione\n\nx\n", encoding="utf-8")
r = merge.merge(d, d / "registrazione", "Anna", ["ToF"])
check(len(r["added"]) == 1, "merge: tratto mancante recuperato dalla diretta")
check(len(r["removed"]) == 1, "merge: frase inventata tolta")
check(any(c["new"].startswith("ToF") for c in r["changes"]), "merge: correzione dal glossario (top -> ToF)")
res = evalkit.evaluate(d, d / "registrazione", 0, 10, "Speaker 1: Oggi parliamo del sensore ToF e del biodigestore.", "Anna", ["ToF"])
check(res["unione fine"]["wer"] == 0 and res["rifinita"]["wer"] > 0, "evalkit: WER (unione fine 0, rifinita > 0)")

# ---- memoria: ricerca, scelta dei tratti per le domande, azioni e promemoria
from datetime import date  # noqa: E402
with tempfile.TemporaryDirectory() as d:
    (Path(d) / "trascrizione.json").write_text(json.dumps({"paragraphs": [
        {"start": 10, "speaker": "Anna", "text": "Il dataset sintetico è pronto, duemila immagini."},
        {"start": 60, "speaker": "Marc", "text": "Per il budget GPU serve l'approvazione di Paolo."}]}), encoding="utf-8")
    (Path(d) / "verbale_ai.json").write_text(json.dumps({"sintesi": "Avanzamento", "azioni": [
        {"chi": "Anna", "cosa": "Mandare le immagini", "entro": "2026-12-01"},
        {"chi": "Marc", "cosa": "Finire le linee guida", "entro": ""}]}), encoding="utf-8")
    jobs = [{"id": "j1", "title": "Call di prova", "added": 0, "dir": d}]
    r = memoria.search(jobs, "SINTETICO e")
    check(r and r[0]["hits"][0]["t"] == 10, "memoria: ricerca senza maiuscole e accenti")
    top = memoria.rank(memoria.chunks(jobs, size=5), "chi approva il budget della GPU?", k=1)
    check(top and "budget" in top[0]["text"], "memoria: per le domande sceglie il tratto giusto")
    acts = memoria.actions(jobs, {}, today=date(2026, 11, 30))
    check([a["when"] for a in acts] == ["settimana", "senza data"], "memoria: azioni ordinate per scadenza")
    todo, st = memoria.due_reminders(acts, {}, today=date(2026, 11, 30))
    again, _ = memoria.due_reminders(acts, st, today=date(2026, 11, 30))
    check(len(todo) == 2 and not again, "memoria: promemoria (domani + lunedì), una volta sola")
    jobs[0]["title"] = "ADAPT AI · call di avanzamento"
    prev = memoria.previous(jobs, {}, title="ADAPT AI demo", today=date(2026, 11, 30))
    none = memoria.previous(jobs, {}, title="Call di avanzamento", today=date(2026, 11, 30))
    check(prev and len(prev["actions"]) == 2 and prev["last"]["sintesi"] and none is None,
          "memoria: dalla volta scorsa (titolo simile, parole generiche escluse)")

seg_out = []
seg = engine.Segmenter(lambda k, a, t: seg_out.append((k, len(a))), partial_every=1e9)
t = np.arange(engine.SR * 2) / engine.SR
x = np.concatenate([np.zeros(engine.SR), 0.3 * np.sin(2 * np.pi * 220 * t).astype(np.float32), np.zeros(engine.SR)])
for i in range(0, len(x), 800):
    seg.feed(x[i:i + 800].astype(np.float32), (i + 800) / engine.SR)
check(any(k == "final" for k, _ in seg_out), "segmentatore: riconosce un tratto di suono")

from faster_whisper import WhisperModel  # noqa: E402
m = WhisperModel("tiny", device="cpu", compute_type="int8", download_root=os.path.join(tempfile.gettempdir(), "sonorus-ci-models"))
segs, _ = m.transcribe(np.zeros(engine.SR, np.float32), language="it")
list(segs)
check(True, f"faster-whisper sulla CPU ({sys.platform})")
if sys.platform != "win32":
    import soundcard  # noqa: F401
    check(True, "soundcard importato (cattura PulseAudio/CoreAudio)")
print("Sonorus selftest: ok")
