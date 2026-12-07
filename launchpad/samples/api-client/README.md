# lpapi — call Launchpad agents as yourself

One file, standard library only (Python 3.9+). Contract:
[`docs/cn/interfaces/api-access.md`](../../docs/cn/interfaces/api-access.md).

```bash
python3 lpapi.py --server https://<console address> --ca-file coa-entry-ca.pem whoami
python3 lpapi.py --server https://<console address> --ca-file coa-entry-ca.pem agents
python3 lpapi.py --server https://<console address> --ca-file coa-entry-ca.pem invoke <agent id> "question"
python3 lpapi.py ... invoke <agent id> "question" --stream          # print the answer as it arrives
python3 lpapi.py ... invoke <agent id> "follow-up" --session <id>   # continue a conversation
python3 lpapi.py ... logout                                         # give the credential back
```

`--server` and `--ca-file` can come from `LPAPI_SERVER` and `LPAPI_CA_FILE`. `--ca-file` is the
console's certificate authority (the file every user imports into their browser,
`/downloads/coa-entry-ca.pem`); there is no switch that turns certificate verification off.

**The first call pairs.** The tool asks the console for an access credential and

- with a browser on this machine: opens the console's confirmation page, the code already filled
  in;
- without one (a server, an SSH session, `--no-browser`): prints the address and an 8-letter
  code — open the address in a browser on any device and type the code.

On that page you see what the program says it is, which machine it says it runs on, when it
asked, and the code. **Confirm only what you started yourself**, then enter your password again at
unified sign-in. The tool is handed a credential of your account, keeps it in
`~/.config/launchpad/credentials.json` (mode 0600; `--credentials` or `LPAPI_CREDENTIALS` for
another place) and prints whose it is and when it ends.

**How long.** Seven days at most, three days without a call, and until you sign out of the
console (or your account is disabled or expires, or you revoke the credential on the console's
*API access* page). When it stops working the next call pairs again.

**In a script that must run as one particular account**, pass `--expect-user <name>`: a
credential confirmed by anybody else is given back and not kept.

Messages are Chinese by default; `LPAPI_LANG=en` for English.
