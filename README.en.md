# AI Background Secretary · abs-lab

abs-lab is a local-first personal context assistant. It turns user-authorized notes and messages into candidate memories, reminders, approved tasks, and explicit profile suggestions. Sensitive actions stay behind a confirmation gate.

## Run the demo in 30 minutes

Requirements: Python 3.10+, Node.js 20+ for the web UI.

```bash
python -m venv .venv
source .venv/bin/activate       # Windows: .venv\\Scripts\\activate
pip install -r requirements-dev.txt
python run.py demo
python -m pytest -q
cd web && npm ci && npm test && npm run build
```

To run the local web app, use `python run.py serve` and open `http://127.0.0.1:8765`. The default mode is offline. Model keys belong in the OS keychain or `~/.abs-lab/config.env`; never commit them.

## Design boundaries

- Memory, learning signals, and profile traits are local SQLite data.
- Learning stores structured evidence and never copies message bodies into signals.
- Inferred profile traits are proposals until the user approves them.
- Sensitive reminders are redacted on non-private notification surfaces.
- Passive adapters and external actions require explicit grants and remain disabled by default.

See [the Chinese README](README.md), [the data map](docs/数据地图.md), [the learning boundary](docs/学习边界.md), and [the security policy](SECURITY.md).
