# aos10-to-aos8-convert

Convert AOS 10 APs back to an AOS 8 controller over SSH (`convert-aos-ap cap <controller>`).

- `revert_aps.py` – CLI (CSV of `ip[,user,pass]`; `AP_USER`/`AP_PASS` env). Dry run by default, `--apply` to convert.
- `revert_gui.py` – web UI on http://127.0.0.1:8809. Loads APs from Central tenants (via the `netops-mcp` Docker image; set `NETOPS_DIR`), select APs, enter one controller IP and SSH credentials.

```
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
NETOPS_DIR=/path/to/netops-mcp ./revert_gui.py
```

Windows: `py -m venv .venv`, `.venv\Scripts\activate`, `pip install -r requirements.txt`, `python revert_gui.py`. Central loading needs Docker Desktop; otherwise paste/upload `name,ip` lines.

Test with a dry run, then a single AP, before a batch. Verify with `show ap database` on the controller.
