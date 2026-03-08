# Consensus Engine

> **Two AI agents walk into a debate. Only verified consensus walks out.**

Consensus Engine is a command-line orchestration framework that runs **Claude Code** (Anthropic) and **OpenAI Codex** as two independent expert agents in an iterative peer-review loop. Each agent reasons about the same problem from its own perspective, critiques the peer's output, and the loop terminates only when **both agents independently emit a structured `[CONSENSUS]` signal** — meaning they genuinely agree there are no remaining issues.

---

## Table of Contents

- [Why This Exists](#why-this-exists)
- [How It Works](#how-it-works)
- [Agent Roles](#agent-roles)
- [Architecture](#architecture)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
  - [Initialize a Session](#initialize-a-session)
  - [Start a Consensus Loop](#start-a-consensus-loop)
  - [Resume an Interrupted Loop](#resume-an-interrupted-loop)
  - [View History](#view-history)
- [Consensus Detection](#consensus-detection)
- [Tool Modes](#tool-modes)
- [Database](#database)
- [Known Trade-offs](#known-trade-offs)
- [Security Notes](#security-notes)

---

## Why This Exists

Single-agent AI reviews have a blind spot problem: the same model that wrote the code reviews it, using the same reasoning patterns that produced the original mistake. Human peer review exists precisely to break this symmetry.

Consensus Engine applies the same principle to AI:

- **Claude** and **Codex** are trained on different data, fine-tuned differently, and make different mistakes.
- Forcing them to critique each other's work surfaces disagreements a single model would never self-generate.
- The structured `[CONSENSUS]` protocol prevents premature agreement — both agents must independently conclude there are no open issues before the loop resolves.
- All conversations are persisted to SQLite. Claude token/cost metadata is stored directly; Codex session metadata and approximate token usage are stored where available, enabling resumption after interruption and a practical audit trail.

Practical use cases include:

| Domain | Example question |
|--------|-----------------|
| **AppSec** | "Review this authentication middleware for OWASP Top 10 vulnerabilities" |
| **Architecture** | "Is this zero-trust network design sound? What are the cryptographic weaknesses?" |
| **Penetration testing** | "Enumerate attack vectors in this Active Directory configuration" |
| **Reverse engineering** | "Analyze this malware sample's persistence and C2 mechanisms" |
| **Secure development** | "Audit this Rust codebase for memory safety and secret leakage risks" |

---

## How It Works

```
┌─────────────────────────────────────────────────────────────────────┐
│                        Consensus Engine                             │
│                                                                     │
│  User question                                                      │
│       │                                                             │
│       ▼                                                             │
│  ┌─────────┐   prompt + peer msg   ┌─────────┐                      │
│  │  CLAUDE │ ─────────────────────▶│  CODEX  │                      │
│  │ (Claude │                       │(OpenAI  │                      │
│  │  Code)  │ ◀─────────────────────│  CLI)   │                      │
│  └─────────┘   critique + reply    └─────────┘                      │
│       │                                 │                           │
│       └──── consensus_flag? ────────────┘                           │
│                    │                                                │
│              both True? ──── No ──▶ next iteration                  │
│                    │                                                │
│                   Yes                                               │
│                    │                                                │
│              Resolved ✓                                             │
└─────────────────────────────────────────────────────────────────────┘
```

**Each iteration:**

1. The **first agent** receives the original question (iteration 1) or the peer's previous response (subsequent iterations).
2. It responds with analysis, code changes, or critique — using its native tools (Read, Write, Bash, Edit for Claude; shell exec for Codex).
3. The response is saved to the database and passed as `peer_message` to the **second agent**.
4. The second agent reviews and responds.
5. Both responses are checked for the `[CONSENSUS]` block.
6. If **both agents** signaled consensus → the question is marked resolved. Otherwise → next iteration.

The loop respects a configurable `max_iterations` limit and can be resumed after interruption.

---

## Agent Roles

Each session is assigned a **role** that sets the system prompt persona for both agents. The two agents in the same role have complementary specializations, forcing them to cover different angles.

| Role | Claude specialization | Codex specialization |
|------|-----------------------|----------------------|
| `appsec` | OWASP Top 10, SAST/DAST, STRIDE threat modeling, CVE analysis | SCA, API security, auth/authz flaws, cloud misconfigs |
| `reverse` | Static analysis, decompilation (IDA/Ghidra), malware analysis | Dynamic analysis, debugging (x64dbg/GDB), unpacking, firmware |
| `pentest` | Web app pentesting, OWASP methodology, exploit development | Network pentesting, AD attacks, red team, C2, lateral movement |
| `architect` | Threat modeling, cryptographic protocols, zero-trust design | Microservices security, cloud-native patterns, DevSecOps pipelines |
| `developer` | Secure coding, input validation, memory safety, crypto implementation | Dependency management, CI/CD security, secrets management, IaC hardening |

---

## Architecture

```
consensus_engine/
├── main.py                  ← CLI entry point (typer)
├── config.py                ← roles, environment, paths
├── requirements.txt
├── .env.example
├── db/
│   ├── __init__.py
│   └── manager.py           ← SQLite persistence
├── runners/
│   ├── base.py              ← PTY subprocess base class
│   ├── claude_runner.py     ← Claude Code CLI integration
│   └── codex_runner.py      ← OpenAI Codex CLI integration
├── engine/
│   ├── consensus.py         ← [CONSENSUS] block detection
│   └── orchestrator.py      ← main loop, prompts, peer handoff
└── ui/
    └── terminal.py          ← Rich TUI panels, approval prompts
```

**Transport layer:** Both runners rely on **PTY-backed stdout** for real-time streaming. Codex runs fully inside a PTY, while Claude uses a hybrid mode: PIPE stdin (required by `claude --print`) plus PTY stdout. This avoids Node.js buffering issues while still satisfying Claude's non-TTY stdin requirement.

**Sentinel bytes** in the inter-process stream:

| Byte | Meaning | Displayed |
|------|---------|-----------|
| `\x01` | Thinking / tool call activity | Spinner only — not saved to DB |
| `\x02` | Token usage and cost | Panel title — not saved to DB |
| `\x03` | Codex session ID from PTY header | Saved to DB for resume |

---

## Prerequisites

| Requirement | Notes |
|-------------|-------|
| **Python 3.11+** | Type union syntax (`X \| Y`) used throughout |
| **Node.js + npm** | Required to install the Claude Code and Codex CLIs globally |
| **Claude Code CLI** | `npm install -g @anthropic-ai/claude-code` — must be authenticated |
| **OpenAI Codex CLI** | `npm install -g @openai/codex` — must be authenticated |
| **Linux / macOS** | PTY-based subprocess (`pty` module). WSL2 works on Windows. |

Verify your installations:

```bash
claude --version   # e.g. 2.1.71 (Claude Code)
codex --version    # e.g. codex-cli 0.111.0
```

---

## Installation

```bash
# 1. Clone the repository
git clone <your-repository-url>
cd <repo-directory>/consensus_engine

# 2. Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 3. Install Python dependencies
pip install -r requirements.txt

# 4. Copy and edit the environment file
cp .env.example .env
$EDITOR .env
```

The SQLite database is created automatically at `../.consensus/consensus.db` (one level above `consensus_engine/`, independent of your working directory).

---

## Configuration

Edit `consensus_engine/.env`:

```bash
# Paths to CLI binaries (defaults work if they are on PATH)
CLAUDE_BIN=claude
CODEX_BIN=codex

# Timeout (seconds) for a single agent response. 0 = no timeout.
AGENT_TIMEOUT=600

# Maximum characters of peer message passed to the next agent.
# Longer messages are intelligently truncated (head+tail, preserving [CONSENSUS]).
PEER_MESSAGE_MAX_CHARS=8000

# Claude tool permission mode
CLAUDE_PERMISSION_MODE=bypassPermissions

# Optional: pin model versions
# CLAUDE_EXTRA_FLAGS=--model claude-opus-4-6
# CODEX_EXTRA_FLAGS=
```

---

## Usage

All commands are run from inside the `consensus_engine/` directory with the virtualenv active:

```bash
cd consensus_engine
source .venv/bin/activate
```

### Initialize a Session

A **session** stores the agent role and acts as a namespace for multiple questions.

```bash
python main.py init
```

You will be prompted to enter:
- A session name (free text, for your reference)
- A role (choose from the numbered list)

Output example:
```
Session name: auth-review-2026
Available roles:
  1. appsec
  2. reverse
  3. pentest
  4. architect
  5. developer
Select role [1]: 1

Session created: a3f7b2c1…  | Role: appsec
Full ID: a3f7b2c1-4e9d-41f0-b887-9c2d3a5e7f1b
```

### Start a Consensus Loop

```bash
python main.py ask <session_id>
```

`session_id` can be the full UUID or the 8-character prefix shown at init.

**Options:**

| Flag | Values | Default | Description |
|------|--------|---------|-------------|
| `--tools` | `suggest-only`, `full-auto` | `suggest-only` | Codex tool execution mode |

**Interactive prompts:**

```
Question (multiline OK — enter an empty line to finish):
> Review our JWT implementation for security vulnerabilities.
> The code is in /home/user/project/auth/jwt.py
>                           ← empty line ends input

Who goes first? [claude/codex] (claude): claude
Max iterations (0 = unlimited, not recommended) (5): 3
```

**What you see while it runs:**

```
╭─ CLAUDE [iter 1] ─── ↑12,450 ↓3,201 $0.0847 ──────────────────╮
│ 💭 Analyzing JWT header validation...                         │
│ 🔧 Read                                                       │
│   ✓ /home/user/project/auth/jwt.py                            │
│                                                               │
│ The implementation has three critical issues:                 │
│ 1. Algorithm confusion attack — `alg: none` is accepted...    │
│ ...                                                           │
╰───────────────────────────────────────────────────────────────╯

╭─ CODEX [iter 1] ─── ~7,585 tok ───────────────────────────────╮
│ 💭 Cross-checking with OWASP JWT cheat sheet                  │
│ 🔧 exec                                                       │
│   → grep -n "algorithms" /home/user/project/auth/jwt.py       │
│   ✓ succeeded in 0.3s                                         │
│                                                               │
│ Confirmed. Additionally, the secret key is loaded from...     │
│ ...                                                           │
╰───────────────────────────────────────────────────────────────╯
```

When both agents reach consensus:

```
✓ Consensus at iteration 2
Summary: JWT implementation has algorithm confusion and hardcoded secret vulnerabilities; fixes were proposed and verified.
```

### Resume an Interrupted Loop

If a loop is interrupted (network error, timeout, Ctrl+C), resume it by question ID:

```bash
# Find the question ID
python main.py history <session_id>

# Resume
python main.py resume <question_id>

# Resume with a different tool mode
python main.py resume <question_id> --tools full-auto
```

The engine restores the exact position in the iteration sequence from the database. Both Claude and Codex native sessions are resumed transparently — neither agent loses memory of prior turns.

### View History

```bash
# List all sessions
python main.py sessions

# List questions and their status in a session
python main.py history <session_id>
```

---

## Consensus Detection

The consensus signal is a **structured block** that agents must emit verbatim at the end of their response when they fully agree:

```
[CONSENSUS]
SUMMARY: <one sentence describing the agreed outcome>
AGREED:
- <agreed point 1>
- <agreed point 2>
OPEN_RISKS:
- <remaining risk, or 'none'>
ORIGINAL_TASK: <restatement of the original question>
ACTIONS_TAKEN:
- <what was done, proposed, or solved>
FILES_CHANGED:
- <file path and change type, or 'none'>
```

**Detection rules (all must pass):**

1. `[CONSENSUS]` token found (case-insensitive)
2. `SUMMARY:` followed by non-empty text
3. `AGREED:` followed by at least one `- item` bullet on the **next line**
4. `OPEN_RISKS:` section present

Only the **last** `[CONSENSUS]` block in the response counts — agents may quote the peer's earlier block without it triggering detection.

The loop resolves **only when both agents signal consensus in the same iteration**. A single agent signaling is not sufficient.

---

## Tool Modes

The `--tools` flag controls how Codex executes shell commands:

| Mode | Codex behavior | Claude behavior |
|------|----------------|-----------------|
| `suggest-only` | Prompts for approval before each shell command | Unchanged; controlled by `CLAUDE_PERMISSION_MODE` (default: `bypassPermissions`) |
| `full-auto` | Auto-approves all tool calls, no interactive prompts | Same as above |

**`suggest-only` approval flow:**

When Codex wants to run a shell command, the TUI pauses and shows a confirmation dialog.
The terminal UI faithfully mirrors the CLI prompt: choices and default are extracted directly
from the literal bracket syntax (e.g. `[y/N/a]`, `[y/n/always]`, `[y/n/skip]`).
For `press enter to confirm` prompts, the UI sends a bare newline.
Example: `Allow write on /tmp/test.py? [y/N/a]:` → choices `y/n/a`, default `n`.

---

## Database

The SQLite database lives at `<project_root>/.consensus/consensus.db` — one level above `consensus_engine/`, independent of your working directory.

**Key tables:**

| Table | Purpose |
|-------|---------|
| `sessions` | Session metadata (name, role, creation time) |
| `questions` | Per-question config (first agent, max iterations, tools mode, resolved flag) |
| `messages` | Full conversation log per iteration and agent, plus stored token/cost metadata where the underlying CLI exposes it |

You can inspect it directly:

```bash
sqlite3 ../.consensus/consensus.db

-- List all questions with status
SELECT id, substr(question,1,60), resolved, created_at FROM questions;

-- Claude cost and token usage by agent
SELECT agent, SUM(tokens_in), SUM(tokens_out), SUM(cost_usd)
FROM messages GROUP BY agent;
```

Notes:

- Claude rows contain token and USD cost data when the CLI reports it.
- Codex rows persist session continuity and approximate output token counts (`~tok`), but do **not** include reliable cost data in the current implementation.

---

## Known Trade-offs

### Growing context on resume

Each time Claude or Codex is resumed, its CLI re-reads the **entire session history**. Context growth is roughly quadratic in the number of iterations. By iteration 5–6 with verbose agents, input tokens can grow significantly.

**Mitigation:** Keep `max_iterations` at 3–5. Use `AGENT_TIMEOUT` in `.env` as a cost safety net.

### Peer message accumulation

Each agent's response footer (`ORIGINAL_TASK`, `ACTIONS_TAKEN`, `FILES_CHANGED`) is preserved in the message that is handed to the peer. Over many iterations this footer stack can grow. The engine applies smart truncation (`_build_peer_message`) that prioritizes the `[CONSENSUS]` block and the reasoning preview, but the footer may still appear inside the preview section on later iterations.

---

## Security Notes

- **Do not run as root.** Codex inherits parent process privileges. Running as root gives Codex unrestricted shell access. The engine warns you on startup if it detects `uid=0`, but does not block execution (some container environments legitimately require it).
- **`full-auto` mode** gives Codex full shell execution without any approval prompt. Use it only in isolated environments or when you trust the question to be low-risk.
- **`bypassPermissions`** allows Claude to read, write, and execute without per-operation prompts. Claude is scoped to the current working directory via `--add-dir`; Codex operates in the same working directory through its own CLI process context.
- All agent subprocesses are spawned with `CLAUDECODE` removed from the environment, preventing recursive Claude Code session conflicts.

### Agent permission asymmetry

`--tools` controls **only Codex**. Claude is always launched with
`CLAUDE_PERMISSION_MODE=bypassPermissions` — it reads, writes, and executes
without per-operation prompts in the current architecture. This is intentional:
`claude --print` (non-interactive mode) does not support interactive approval
prompts over stdin. If you need to gate Claude's file writes, run the tool in
an isolated directory or Docker container.

In short: `--tools suggest-only` gives you human oversight of Codex; Claude
remains autonomous regardless of that flag.

---
