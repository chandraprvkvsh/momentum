# Security

This project is a pre-release, local-only tool. It has no hosted service.

- Secrets (`LLM_API_KEY`) come from the environment or a `0600` env file. They are never
  stored in the database, logged or printed.
- The local web UI is meant to listen on `127.0.0.1` only.

To report a vulnerability, please open a private security advisory on the repository
host, or contact the maintainer directly. Do not include real secrets or personal data in
a report. There is no bug bounty.
