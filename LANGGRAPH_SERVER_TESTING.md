# Testing with `langgraph dev` on the server

This guide runs LangGraph Studio alongside the live orchestrator without
changing the system Python, the production virtual environment, or any other
project. The test server binds only to `127.0.0.1:2024` and is reached through
an SSH tunnel.

## Server details

```text
SSH: tulsi@miami.freeschema.com
SSH port: 2222
Live repository: /var/www/html/multiagent-ai-product-orchestrator
Live systemd service: orchestrator
LangGraph test port: 2024
```

`orchestrator.service` and `langgraph dev` are separate processes. Do not
restart the production service to start LangGraph Studio.

## Reuse the existing test environment

The current test environment is located at:

```text
/tmp/multiagent-langgraph-test-20260827-034553
```

### 1. Connect to the server

Run in local PowerShell:

```powershell
ssh -p 2222 tulsi@miami.freeschema.com
```

### 2. Start the isolated LangGraph server

Run on the server:

```bash
cd /tmp/multiagent-langgraph-test-20260827-034553

export LLM_PROVIDER=stub
export SEARCH_PROVIDER=duckduckgo
export LANGSMITH_TRACING=false
export OPENAI_API_KEY=
export GOOGLE_PLACES_API_KEY=
export CLIENT_ID=
export CLIENT_SECRET=
export BOOM_ENTITY_ID=
export MCP_SERVER_URL=
export MCP_JWT=
export SMTP_HOST=
export SMTP_USERNAME=
export SMTP_PASSWORD=
export LOG_LEVEL=WARNING

export LLM_PROVIDER=openai
export LANGSMITH_TRACING=false
export OPENAI_API_KEY=
export GOOGLE_PLACES_API_KEY=

export CLIENT_ID=
export CLIENT_SECRET=
export BOOM_ENTITY_ID=
export MCP_SERVER_URL=https://marketingnode.freeschema.com/api/v1/mcp
export MCP_JWT=
export BOOM_URL=https://boomconsole.com
export BOOM_NODE_URL=https://boomconsole.com
export LOG_LEVEL=WARNING

./.venv311/bin/langgraph dev \
  --host 127.0.0.1 \
  --port 2024 \
  --no-browser
```

Wait for output similar to:

```text
Ready!
API: http://127.0.0.1:2024
```

Leave this terminal open.

### 3. Create the SSH tunnel

Open a second PowerShell window on the local computer and run this as one
line. PowerShell does not use `\` as a line-continuation character.

```powershell
ssh -p 2222 -N -L 2024:127.0.0.1:2024 tulsi@miami.freeschema.com
```

A successful tunnel normally produces no output and keeps the terminal
occupied. Leave it running.

Verify the tunnel from a third PowerShell window if needed:

```powershell
Invoke-WebRequest http://127.0.0.1:2024/docs -UseBasicParsing
```

### 4. Open LangGraph Studio

Open this URL in the local browser:

```text
https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024
```

Select the `campaign_orchestrator` graph (or `article_orchestrator` for the article-writing
graph) and create a new thread for every test.

## Test inputs

If Studio displays a field specifically named `campaign_request`, paste only
the inner object shown below.

### Specific-contact test

```json
{
  "contacts": [
    {
      "company_name": "LangGraph Test Company",
      "email": "qa@example.com",
      "location": "Kathmandu",
      "industry": "Jewelry retail"
    }
  ]
}
```

### Lead-generation test

Use `in` between the industry and location. Begin with three contacts; large
requests can trigger hundreds of searches and website fetches.

```json
{
  "query": "photographers in Houston",
  "number_of_contacts": 3
}
```

If Studio is showing one raw JSON editor for the entire graph state, wrap the
same input once:

```json
{
  "campaign_request": {
    "query": "photographers in Houston",
    "number_of_contacts": 3
  }
}
```

Do not double-wrap `campaign_request`. Use plain JSON characters; do not paste
HTML entities such as `&#x20;` or escaped field names such as
`requested\_contacts`.

## Expected behavior in safe test mode

The test environment deliberately disables external writes. These messages
are expected:

```text
[LLM] provider=stub
mftsccs (ccs SDK) is not installed - DB sync skipped
no audience_group_concept_id available
```

Because BoomConsole and campaign integrations are disabled, choose `skip` at
the email-review interrupt when testing the complete graph flow. This avoids
attempting to create a real campaign.

## Stop testing

Press `Ctrl+C` in the server terminal to stop `langgraph dev`. Press `Ctrl+C`
in the local tunnel terminal to stop the SSH tunnel. Neither action stops the
production `orchestrator.service`.

## One-time setup if `/tmp` was cleared

Directories under `/tmp` may disappear after a reboot or cleanup. If the test
directory no longer exists, reconnect to the server and run:

```bash
cd /var/www/html/multiagent-ai-product-orchestrator

TEST_REPO="/tmp/multiagent-langgraph-test-$(date +%Y%m%d-%H%M%S)"
git worktree add --detach "$TEST_REPO" HEAD
cd "$TEST_REPO"

TEST_ROOT="$(pwd)"

curl -LsSf https://astral.sh/uv/install.sh | \
  env UV_UNMANAGED_INSTALL="$TEST_ROOT/.tools" sh

export UV_PYTHON_INSTALL_DIR="$TEST_ROOT/.uv-python"
export UV_CACHE_DIR="$TEST_ROOT/.uv-cache"

"$TEST_ROOT/.tools/uv" venv \
  --python 3.11 \
  "$TEST_ROOT/.venv311"

"$TEST_ROOT/.tools/uv" pip install \
  --python "$TEST_ROOT/.venv311/bin/python" \
  -e '.[dev]'

touch .env
./.venv311/bin/python --version
./.venv311/bin/langgraph --version
ss -ltnp | grep ':2024' || echo "Port 2024 is free"
```

Everything installed by these commands remains inside the temporary test
worktree. No `sudo` is used, system Python remains unchanged, and production
continues to use its existing environment and port `8000`.

After setup, follow **Reuse the existing test environment**, substituting the
new path printed in `$TEST_REPO`.

## Live-service commands (reference only)

These commands manage the production service and are not needed for
LangGraph Studio testing:

```bash
sudo systemctl stop orchestrator
sudo systemctl start orchestrator
sudo systemctl status orchestrator
sudo systemctl restart orchestrator
sudo journalctl -u orchestrator -f
```
