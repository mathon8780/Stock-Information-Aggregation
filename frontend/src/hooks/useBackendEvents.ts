import { useEffect, useRef } from 'react';
import { eventsUrl } from '../api/client';

export type BackendEvent = {
  type: string;
  payload?: Record<string, unknown>;
  timestamp?: string;
};

export function useBackendEvents(eventTypes: string[], callback: (event: BackendEvent) => Promise<void> | void, debounceMs = 250, token?: string) {
  const callbackRef = useRef(callback);
  const typesKey = eventTypes.join('|');

  useEffect(() => {
    callbackRef.current = callback;
  }, [callback]);

  useEffect(() => {
    const allowed = new Set(eventTypes);
    const source = !token && window.EventSource ? new EventSource(eventsUrl()) : undefined;
    const controller = new AbortController();
    let reconnect: number | undefined;
    let timer: number | undefined;
    let latestEvent: BackendEvent | undefined;

    const schedule = (event: BackendEvent) => {
      if (document.visibilityState === 'hidden') return;
      latestEvent = event;
      if (timer !== undefined) window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        timer = undefined;
        void callbackRef.current(latestEvent ?? event);
      }, debounceMs);
    };

    const handleData = (data: string) => {
      try {
        const event = JSON.parse(data) as BackendEvent;
        if (event.type === 'connected') return;
        if (allowed.size === 0 || allowed.has(event.type)) schedule(event);
      } catch {
        // Ignore malformed event frames. The browser will keep the stream open.
      }
    };
    const handleMessage = (message: MessageEvent) => handleData(message.data);
    const eventListeners: Array<[string, EventListener]> = [];

    if (source) {
      source.onmessage = handleMessage;
      eventTypes.forEach((eventType) => {
        const listener = handleMessage as EventListener;
        source.addEventListener(eventType, listener);
        eventListeners.push([eventType, listener]);
      });
    }

    const connectPrivate = async () => {
      try {
        const response = await fetch(eventsUrl(), {
          headers: { Accept: 'text/event-stream', Authorization: `Bearer ${token}` },
          signal: controller.signal,
        });
        if (response.status === 401) {
          schedule({ type: 'visibility.resumed' });
          return;
        }
        if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffered = '';
        for (;;) {
          const chunk = await reader.read();
          if (chunk.done) break;
          buffered += chunk.value;
          const lines = buffered.split('\n');
          buffered = lines.pop() ?? '';
          for (const line of lines) {
            if (line.startsWith('data:')) handleData(line.slice(5).trim());
          }
        }
      } catch {
        // Reconnect after an interrupted connection.
      }
      if (!controller.signal.aborted) reconnect = window.setTimeout(() => void connectPrivate(), 1500);
    };
    if (token) void connectPrivate();

    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        schedule({ type: 'visibility.resumed' });
      }
    };

    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      if (reconnect !== undefined) window.clearTimeout(reconnect);
      controller.abort();
      eventListeners.forEach(([eventType, listener]) => source?.removeEventListener(eventType, listener));
      source?.close();
    };
  }, [debounceMs, token, typesKey]);
}
