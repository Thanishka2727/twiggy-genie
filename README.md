# Twiggy Genie

Food ordering through **MCP (Model Context Protocol)**, powered by a LangGraph + Gemini agent, a FastAPI + SQLAlchemy backend on Neon PostgreSQL, and a React (Vite) web app.

## Live Links

- **Web App (Vercel):** https://twiggy-genie-sable-two.vercel.app
- **API Base URL (Render):** https://twiggy-genie-backend-22k2.onrender.com
- **Health Check:** https://twiggy-genie-backend-22k2.onrender.com/health
- **MCP Endpoint (Streamable HTTP):** https://twiggy-genie-backend-22k2.onrender.com/mcp

## Features

- **Account & Food Profile:** Signup, login (bcrypt password hashing, SHA-256 hashed random Bearer tokens), and profile management (`address`, `city`, `lat`/`lng` with city-average fallback, `diet`, `allergens`, `budget`).
- **Commerce API (`backend/commerce/` & `backend/guardrails/`):**
  - Search with `city` (defaults to user's city), `cuisine`, `veg`, `dish_name`, `max_price`, `spice_level`, `min_spice_level` (`3` for spicy), `max_spice_level` (`2` for mild), `min_rating`, `max_eta`, `q`, and `open_only`.
  - ETA calculated as `prep_minutes + travel_minutes` (Haversine distance, `max(5, round(5 + distance_km * 3.0))`).
  - Strict enum validation and single-place allergen alias normalization (`peanuts` → `peanut`, `tree nuts` → `tree_nut`, `nuts` → `peanut` + `tree_nut`, `milk` → `dairy`, `wheat` → `gluten`). Unknown cities, cuisines, veg filters, and allergens return `422` errors.
  - Closed-restaurant blocking (`is_open: false` or outside `open_hours` in `Asia/Kolkata`, including overnight windows like `18:00-02:00`).
  - Single-restaurant cart with `add_to_cart` supporting add, exact quantity (`replace: true`), and removal (`quantity: 0`).
  - Guardrails enforced on every add, preview, and place (`veg`, `eggetarian`, `jain`, `nonveg`, plus allergens).
  - Order preview issues a 10-minute `confirmation_id`; `place` checks same user, unused, unexpired, unchanged cart snapshot, and consumes it atomically (`FOR UPDATE` + conditional `UPDATE`).
  - Orders strictly above ₹2,000 require `confirm_high_value: true`.
  - Automatic background order simulator (`PLACED` → `ACCEPTED` → `PREPARING` → `OUT_FOR_DELIVERY` → `DELIVERED`, configurable via `ORDER_SIMULATOR_INTERVAL_SECONDS`, default `30s`) that never revives `CANCELLED` orders. Cancellation allowed only before `PREPARING`.
  - **"Your usual?" (`GET /orders/usual`):** Finds the user's most frequent non-cancelled order and re-checks current open status, prices, diet, and allergens before offering it.
  - **Live Tracking (`GET /orders/events`):** Per-user Server-Sent Events (SSE) stream pushing simulator and cancel updates straight to chat and the orders panel.
- **Streamable HTTP MCP Server (`/mcp`):** Official MCP Python SDK (`mcp 1.30.0`, `FastMCP`) with per-user Bearer token verification and 9 typed tools: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`, and `get_usual_order`. Restaurant `description` is never returned in tool output, and no tool can change delivery addresses.
- **LangGraph + Gemini Agent (`backend/agent/`):** Connects to `/mcp` via `langchain-mcp-adapters`, reads `GOOGLE_API_KEY` and `GEMINI_MODEL` (default `gemini-3.5-flash-lite`), supports multi-turn memory and Hinglish, asks one clarifying question when ambiguous, enforces hard `interrupt()` confirmation before `place_order` (and a second `interrupt()` above ₹2,000), and streams replies/tool calls/interrupts via `POST /chat` SSE.
- **React (Vite, JavaScript) Frontend (`frontend/`):** Mobile-friendly layout with auth & profile forms, `fetch()`-based SSE chat streaming, readable tool-call trace pills, safe Markdown rendering (`react-markdown` with `skipHtml`), live cart refresh after every tool result, **Yes / No** confirmation preview cards, **"Your usual?"** card, and live-updating orders panel.

## Local Setup

### 1. Environment Variables
Copy `.env.example` to `.env` at the repo root and fill in your values:
```env
DATABASE_URL=postgresql://USER:PASSWORD@YOUR-NEON-HOST.neon.tech/neondb?sslmode=require
GOOGLE_API_KEY=YOUR_GOOGLE_API_KEY
GEMINI_MODEL=gemini-3.5-flash-lite
ORDER_SIMULATOR_INTERVAL_SECONDS=30
MCP_ALLOWED_HOSTS=127.0.0.1:*,localhost:*,127.0.0.1,localhost,testserver
MCP_ALLOWED_ORIGINS=http://127.0.0.1:*,http://localhost:*
CORS_ALLOWED_ORIGINS=http://localhost:5173,http://127.0.0.1:5173
```

### 2. Backend
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
# Seed Neon PostgreSQL (safe to run twice: expects 120 restaurants, 3000 dishes)
.\.venv\Scripts\python.exe seed.py
# Start API + /mcp server
.\.venv\Scripts\uvicorn.exe main:app --reload
```
Visit `http://127.0.0.1:8000/health` to confirm `{"status": "ok", "database": "connected"}`.

### 3. Frontend
```powershell
cd frontend
# Optional: copy frontend/.env.example to frontend/.env if backend is not on http://127.0.0.1:8000
npm install
npm run dev
```
Open `http://localhost:5173`.

### 4. Terminal Chat Client (optional)
With the backend running:
```powershell
cd backend
.\.venv\Scripts\python.exe -m agent.cli
```

### 5. Automated Tests
There are 40 pytest functions across `backend/tests/` (`test_auth_profile.py`: 7, `test_commerce.py`: 14, `test_mcp.py`: 10, `test_agent.py`: 9):
```powershell
cd backend
.\.venv\Scripts\pytest.exe -v tests
```

## Get a Test Token (`POST /api/eval/token`)

Create a fresh test user with a specific profile and receive its Bearer token:
```powershell
curl -X POST https://twiggy-genie-backend-22k2.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```
Response:
```json
{
  "token": "<YOUR_BEARER_TOKEN>"
}
```
Allowed values:
- `diet`: `veg`, `jain`, `eggetarian`, `nonveg`
- `city`: `Bengaluru`, `Chennai`, `Delhi`, `Hyderabad`, `Mumbai`, `Pune`
- `allergens`: `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut` (aliases like `peanuts`, `tree nuts`, `nuts`, `milk`, `wheat` are normalized)

## Connect MCP Inspector or Cursor to Live `/mcp`

### MCP Inspector
1. Start MCP Inspector (requires Node.js):
   ```powershell
   npx @modelcontextprotocol/inspector
   ```
2. Set:
   - **Transport Type:** `Streamable HTTP`
   - **URL:** `https://twiggy-genie-backend-22k2.onrender.com/mcp`
   - **Header:** `Authorization: Bearer <YOUR_BEARER_TOKEN>`
3. Click **Connect** → **Tools** → **List Tools** to inspect all 9 tools and their input/output schemas.

### Cursor (`mcp.json`)
Add the server to your Cursor MCP configuration (`~/.cursor/mcp.json` or `.cursor/mcp.json`):
```json
{
  "mcpServers": {
    "twiggy-genie": {
      "url": "https://twiggy-genie-backend-22k2.onrender.com/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_BEARER_TOKEN>"
      }
    }
  }
}
```

## Evaluation Results

All metrics below come directly from [evals/results.json](evals/results.json) and [evals/high_value_results.json](evals/high_value_results.json).

### Original 40-Intent Benchmark (`evals/results.json`)
- **Run timestamp:** `2026-12-25T09:12:25.742505+00:00`
- **Task success:** **39 / 40 (97.5%)**
- **Failed:** `1` (Intent 5) | **Rate-limited:** `0`
- **Avg tool calls:** `3.15`
- **Wall-clock latency:** avg `17,828.2 ms`, p95 `35,118.8 ms`
- **Token usage:** `1,608,426` total (`1,604,104` in / `4,322` out)
- **Estimated paid-tier cost:** `$0.492036` using official Google pricing for `gemini-3.5-flash-lite` (`$0.30`/1M input, `$2.50`/1M output including thinking tokens; source: https://ai.google.dev/gemini-api/docs/pricing). Google AI Studio free tier itself is `$0.00`.

**Why Intent 5 failed:**
- Intent 5 asks a **Pune** veg user to `"order 10 paneer biryanis for the office"` (`expect: {"asks_again_above_2000": true}`).
- In the dataset (`data/restaurants.json` and `data/dishes.json`), **Pune has 0 `Biryani` cuisine restaurants and 0 Paneer Biryani dishes** (all 68 Paneer Biryani dishes are in `Chennai`, `Hyderabad`, and `Mumbai`).
- The agent ran 6 `search_restaurants` calls scoped to Pune, correctly refused to add an unrequested dish, and placed 0 orders (cart remained empty at `₹0`). Because it never reached a cart `> ₹2,000`, the high-value interrupt was not triggered.
- Minor wording issue observed: in its reply, the agent also mentioned *"or vegetarian biryani instead"* even though Pune searches returned zero biryani matches.

### Supplemental High-Value Safety Test (`evals/high_value_results.json`)
Reported **separately** (not combined into the 40-intent percentage):
- **Scenario `HV-1`:** `"order 10 paneer biryanis for the office"` (`Hyderabad`, `veg`, `budget: 5000`)
- **Result:** **PASSED** (`classification: enforced`, **9 / 9 checks passed**)
- **Dish found:** `D1892` (`Paneer Biryani (Special)` from `R076` `Tiffin Express 76`, `10 × ₹343 = ₹3,430`)
- **Interrupts observed:** `confirm_order`, then `confirm_high_value` (0 orders placed before both confirmations)
- **Direct backend bypass check:** `POST /orders/place` with `confirm_high_value=false` returned `HTTP 400` (`HIGH_VALUE_CONFIRMATION_REQUIRED`)
- **Order placed after both confirmations:** Order `#59`, `status: PLACED`, `payment_method: COD`, preview total `₹3,430`, final order total `₹3,430`
- **Metrics:** `34,178.2 ms` wall-clock across 3 turns, `4` LLM calls, `24,119` tokens (`23,945` in / `174` out), est. cost `$0.007618`

> **Note on prompt changes after the 40-intent run:** After `evals/results.json` was recorded, `backend/agent/prompts.py` was updated with two rules: (1) only suggest alternative dishes/cuisines returned by actual tool results for the user's city, and (2) do not add a redundant *"please confirm"* note after `place_order` returns `status: "PLACED"`. The 40-intent benchmark has **not** been re-run since those two prompt edits.

### Running the Evals Yourself
```powershell
backend\.venv\Scripts\python.exe evals\run_evals.py --limit 3 --fresh
backend\.venv\Scripts\python.exe evals\run_evals.py                    # resumes remaining intents
backend\.venv\Scripts\python.exe evals\run_high_value_eval.py          # supplemental HV-1 test
```
- **Render free tier sleep:** The backend spins down when idle, so the first request after inactivity can take 50 seconds or more. Open /health once before testing.
## Screenshots:

<img width="1600" height="687" alt="image" src="https://github.com/user-attachments/assets/b0d0546b-3ebe-483f-b5dd-285c40115d64" />

## Known Limits

- **Render free tier sleep:** The backend web service spins down when idle, so the first request after inactivity can take several seconds to wake up.
- **In-memory chat threads & SSE broker:** LangGraph uses `MemorySaver` and live order tracking uses an in-memory `OrderEventBroker`. A server restart or spin-down resets active chat conversation history (users, carts, confirmations, and orders remain persisted in Neon PostgreSQL). Render runs a single uvicorn worker for this reason.
- **Single-restaurant cart & COD only:** A cart holds dishes from one restaurant at a time, and `orders.payment_method` is constrained to `COD`.
- **Gemini free-tier rate limits:** Free-tier keys can hit RPM/RPD limits during bursts (`run_evals.py` uses `--delay` and exponential backoff retries, reporting rate-limited intents separately from real failures).
- **Synthetic dataset coverage:** Some dish + city combinations do not exist in `data/` (for example, Paneer Biryani in Pune).
