/** M1 WebSocket event subscription with replay and reconnect. */
export type AbsEvent = {
  event_id?: string;
  type: string;
  created_at?: string;
  payload?: Record<string, unknown>;
  sensitive?: boolean;
};

export type EventSubscription = { close: () => void };

export function connectEvents(
  url: string,
  onEvent: (event: AbsEvent) => void,
  onState?: (state: "connecting" | "open" | "closed" | "retrying") => void,
): EventSubscription {
  let socket: WebSocket | null = null;
  let closed = false;
  let lastEvent = "";
  let retry = 250;
  let timer: ReturnType<typeof setTimeout> | undefined;

  const connect = () => {
    if (closed) return;
    onState?.("connecting");
    const separator = url.includes("?") ? "&" : "?";
    socket = new WebSocket(lastEvent ? `${url}${separator}since=${encodeURIComponent(lastEvent)}` : url);
    socket.onopen = () => { retry = 250; onState?.("open"); };
    socket.onmessage = (message) => {
      const event = JSON.parse(message.data) as AbsEvent;
      if (event.event_id) lastEvent = event.event_id;
      if (event.type !== "heartbeat") onEvent(event);
    };
    socket.onclose = () => {
      socket = null;
      if (closed) return;
      onState?.("retrying");
      timer = setTimeout(connect, retry);
      retry = Math.min(retry * 2, 10_000);
    };
  };
  connect();
  return { close: () => { closed = true; if (timer) clearTimeout(timer); socket?.close(); onState?.("closed"); } };
}
