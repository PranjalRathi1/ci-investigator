Answers of the summary call (overall summary + "In simple terms"), replayed by
`tests/test_plain.py::test_recorded_summary_answers` against the REAL project context of demo run #18
(built from `tests/fixtures/PranjalRathi1_ci-investigator-demo_48623161495.json`).

Every `*.txt` here must give a non-empty overall summary (the template one when the answer has none), and per
failing test either the model's plain text or a note naming the rule that replaced it.

`live_run18.txt` is the REAL recorded answer of the live run: an empty string. The model is a reasoning model and
its hidden reasoning used the whole 600-token output cap (finish_reason "length"); see tests/test_reasoning.py.
The `variant_*.txt` files are reconstructions of the shapes a model answer can take (they are NOT recorded
model output). To add another real answer, copy the raw output of the summary call from Langfuse into a new
`.txt` file here and run `pytest tests/test_plain.py -k recorded`.
