import { invoke } from "@tauri-apps/api/core";

interface NpcCardPayload {
  name: string;
  status: string;
  bullets: string[];
  game_title?: string;
  speaker_detected?: string | null;
  ocr_excerpt?: string;
  source_mode?: "llm" | "fts5_fallback" | "ocr_only";
  ocr_ms?: number;
  total_ms?: number;
}

interface ToastPayload {
  title?: string;
  subtitle?: string;
}

interface OverlayMessage {
  type: "card_show" | "card_hide" | "card_loading" | "toast" | "status" | "recap_show" | "recap_hide" | "spotlight_answer";
  payload: Record<string, unknown>;
}

const WS_URL = "ws://127.0.0.1:8765/ws";

const cardEl = document.getElementById("npc-card") as HTMLElement;
const gameEl = document.getElementById("card-game") as HTMLElement;
const nameEl = document.getElementById("card-name") as HTMLElement;
const statusEl = document.getElementById("card-status") as HTMLElement;
const bulletsEl = document.getElementById("card-bullets") as HTMLUListElement;
const sourceBadgeEl = document.getElementById("card-source-badge") as HTMLElement;
const excerptEl = document.getElementById("card-ocr-excerpt") as HTMLElement;
const timingEl = document.getElementById("card-timing") as HTMLElement;
const toastEl = document.getElementById("toast-pill") as HTMLElement;
const toastTitleEl = document.getElementById("toast-title") as HTMLElement;
const toastSubtitleEl = document.getElementById("toast-subtitle") as HTMLElement;

let toastTimer: number | undefined;

const SOURCE_LABELS: Record<string, string> = {
  llm: "LLM + FTS5",
  fts5_fallback: "FTS5 Fallback",
  ocr_only: "WinRT OCR",
};

function isTauriRuntime(): boolean {
  return "__TAURI_INTERNALS__" in window;
}

export async function setClickThrough(ignore: boolean): Promise<void> {
  if (!isTauriRuntime()) {
    return;
  }
  await invoke("set_click_through", { ignore });
}

function renderNpcCard(data: NpcCardPayload): void {
  gameEl.textContent = data.game_title || "RPG Chronicle";
  nameEl.textContent = data.name || "Character";
  statusEl.textContent = data.status || "";

  bulletsEl.replaceChildren();
  for (const item of data.bullets || []) {
    const li = document.createElement("li");
    li.textContent = item;
    bulletsEl.appendChild(li);
  }

  const mode = data.source_mode || "fts5_fallback";
  sourceBadgeEl.textContent = SOURCE_LABELS[mode] || mode;
  excerptEl.textContent = data.ocr_excerpt ? `«${data.ocr_excerpt}»` : "";

  const parts: string[] = [];
  if (typeof data.ocr_ms === "number" && data.ocr_ms > 0) {
    parts.push(`OCR ${data.ocr_ms.toFixed(0)}ms`);
  }
  if (typeof data.total_ms === "number" && data.total_ms > 0) {
    parts.push(`Total ${data.total_ms.toFixed(0)}ms`);
  }
  timingEl.textContent = parts.join(" · ");

  cardEl.classList.remove("hidden");
}

function hideNpcCard(): void {
  cardEl.classList.add("hidden");
}

function showToast(data: ToastPayload): void {
  if (!cardEl.classList.contains("hidden")) {
    return;
  }
  toastTitleEl.textContent = data.title || "Artifact Saved";
  toastSubtitleEl.textContent = data.subtitle || "";
  toastEl.classList.remove("hidden");
  if (toastTimer !== undefined) {
    window.clearTimeout(toastTimer);
  }
  toastTimer = window.setTimeout(() => {
    toastEl.classList.add("hidden");
    toastTimer = undefined;
  }, 1800);
}

function connectWebSocket(): void {
  const ws = new WebSocket(WS_URL);

  ws.onmessage = (event: MessageEvent<string>) => {
    try {
      const msg = JSON.parse(event.data) as OverlayMessage;
      if (msg.type === "card_show") {
        toastEl.classList.add("hidden");
        renderNpcCard(msg.payload as unknown as NpcCardPayload);
      } else if (msg.type === "card_hide") {
        hideNpcCard();
      } else if (msg.type === "toast") {
        showToast(msg.payload as unknown as ToastPayload);
      }
    } catch (err) {
      console.error("Failed to parse overlay WS message:", err);
    }
  };

  ws.onclose = () => {
    setTimeout(connectWebSocket, 1200);
  };

  ws.onerror = () => {
    ws.close();
  };
}

// Ensure default click-through mode in Tauri v2 when mounted
void setClickThrough(true);
connectWebSocket();
