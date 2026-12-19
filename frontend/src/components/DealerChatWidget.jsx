import { useEffect, useRef, useState } from 'react';
import { api, apiUpload } from '../api';

const VOICE_LANGS = [
  { code: 'auto', label: 'Auto', speech: 'en-US', stt: 'en' },
  { code: 'en', label: 'EN', speech: 'en-US', stt: 'en' },
  { code: 'ur', label: 'اردو', speech: 'ur-PK', stt: 'ur' },
  { code: 'hi', label: 'हिंदी', speech: 'hi-IN', stt: 'hi' },
];

const TABLE_COLUMNS = {
  list_linked_landlords: ['landlord_name', 'property_title', 'status'],
  list_properties: ['id', 'title', 'city', 'monthly_rent', 'is_occupied'],
  list_listings: ['id', 'property_title', 'is_vacant', 'listing_notes'],
  list_inquiries: ['id', 'prospective_tenant_name', 'contact_number', 'property_title', 'status'],
  list_commissions: ['id', 'property_title', 'amount', 'status', 'deal_closed_date'],
  list_agreements: ['id', 'title', 'property_title', 'created_at'],
};

function getSpeechRecognition() {
  return window.SpeechRecognition || window.webkitSpeechRecognition || null;
}

function isUrduScript(text) {
  return /[\u0600-\u06FF]/.test(text || '');
}

function prettyKey(key) {
  return String(key).replace(/_/g, ' ');
}

function formatValue(value) {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

function ToolResultView({ result }) {
  const { tool, data } = result;
  if (data === null || data === undefined) return null;
  if (typeof data === 'object' && !Array.isArray(data) && data.error) {
    return <div className="dchat-tool-error">{String(data.error)}</div>;
  }
  if (Array.isArray(data)) {
    if (data.length === 0) {
      return <div className="dchat-tool-card"><p className="muted">No records.</p></div>;
    }
    if (typeof data[0] !== 'object' || data[0] === null) {
      return (
        <div className="dchat-tool-card">
          {data.map((item, i) => <div key={i}>{formatValue(item)}</div>)}
        </div>
      );
    }
    const preferred = TABLE_COLUMNS[tool] || Object.keys(data[0]).slice(0, 5);
    const cols = preferred.filter((c) => c in data[0]);
    const finalCols = cols.length ? cols : Object.keys(data[0]).slice(0, 5);
    return (
      <div className="dchat-tool-card">
        <div className="dchat-table-wrap">
          <table className="dchat-table">
            <thead>
              <tr>{finalCols.map((c) => <th key={c}>{prettyKey(c)}</th>)}</tr>
            </thead>
            <tbody>
              {data.slice(0, 25).map((row, i) => (
                <tr key={row.id ?? i}>
                  {finalCols.map((c) => <td key={c}>{formatValue(row[c])}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    );
  }
  if (typeof data === 'object') {
    const entries = Object.entries(data);
    const scalars = entries.filter(([, v]) => typeof v !== 'object' || v === null);
    const nested = entries.filter(([, v]) => typeof v === 'object' && v !== null);
    return (
      <div className="dchat-tool-card">
        {scalars.length > 0 && (
          <div className="dchat-kv">
            {scalars.map(([k, v]) => (
              <div key={k} className="dchat-kv-item">
                <span className="muted">{prettyKey(k)}</span>
                <strong>{formatValue(v)}</strong>
              </div>
            ))}
          </div>
        )}
        {nested.map(([k, v]) => (
          <div key={k} className="dchat-nested">
            {Array.isArray(v) && v.length > 0 && (
              <ToolResultView result={{ tool: k, data: v }} />
            )}
            {!Array.isArray(v) && (
              <pre className="dchat-pre">{JSON.stringify(v, null, 2)}</pre>
            )}
          </div>
        ))}
      </div>
    );
  }
  return <div className="dchat-tool-card">{formatValue(data)}</div>;
}

export default function DealerChatWidget() {
  const [open, setOpen] = useState(false);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [voiceLang, setVoiceLang] = useState('auto');
  const [ttsOn, setTtsOn] = useState(() => localStorage.getItem('rentaasan_chat_tts') === '1');
  const [listening, setListening] = useState(false);
  const [recording, setRecording] = useState(false);
  const [fallbackOnly, setFallbackOnly] = useState(() => !getSpeechRecognition());

  const listRef = useRef(null);
  const recognitionRef = useRef(null);
  const mediaRecorderRef = useRef(null);
  const chunksRef = useRef([]);

  const voiceCfg = VOICE_LANGS.find((v) => v.code === voiceLang) || VOICE_LANGS[0];

  useEffect(() => {
    if (listRef.current) {
      listRef.current.scrollTop = listRef.current.scrollHeight;
    }
  }, [messages, loading, open]);

  useEffect(() => {
    localStorage.setItem('rentaasan_chat_tts', ttsOn ? '1' : '0');
  }, [ttsOn]);

  function speak(text, userText) {
    if (!ttsOn || !text || !window.speechSynthesis) return;
    try {
      window.speechSynthesis.cancel();
      const utter = new SpeechSynthesisUtterance(text);
      utter.lang = isUrduScript(userText) || isUrduScript(text) ? 'ur-PK' : 'en-US';
      window.speechSynthesis.speak(utter);
    } catch {
      /* text-to-speech is optional */
    }
  }

  function buildHistory() {
    return messages
      .filter((m) => m.content)
      .slice(-10)
      .map((m) => ({ role: m.role, content: m.content.slice(0, 4000) }));
  }

  async function sendMessage(text) {
    const message = (text ?? input).trim();
    if (!message || loading) return;
    setError('');
    setInput('');
    const history = buildHistory();
    setMessages((prev) => [...prev, { role: 'user', content: message }]);
    setLoading(true);
    try {
      const data = await api('/api/dealer/chat', {
        method: 'POST',
        body: { message, history },
      });
      setMessages((prev) => [
        ...prev,
        {
          role: 'assistant',
          content: data.reply || '',
          tool_results: data.tool_results || [],
          pending_action: data.pending_action || null,
        },
      ]);
      speak(data.reply, message);
    } catch (err) {
      setError(err.message || 'Chat request failed.');
    } finally {
      setLoading(false);
    }
  }

  async function confirmAction(msgIndex, action) {
    if (loading) return;
    setError('');
    setLoading(true);
    try {
      const data = await api('/api/dealer/chat', {
        method: 'POST',
        body: { confirmation_token: action.confirmation_token },
      });
      setMessages((prev) => {
        const next = [...prev];
        next[msgIndex] = { ...next[msgIndex], pending_action: null, pending_done: true };
        next.push({
          role: 'assistant',
          content: data.reply || '',
          tool_results: data.tool_results || [],
        });
        return next;
      });
      speak(data.reply, '');
    } catch (err) {
      setError(err.message || 'Action failed.');
    } finally {
      setLoading(false);
    }
  }

  function cancelAction(msgIndex) {
    setMessages((prev) => {
      const next = [...prev];
      next[msgIndex] = { ...next[msgIndex], pending_action: null, pending_done: true };
      next.push({ role: 'assistant', content: 'Cancelled. Nothing was changed.' });
      return next;
    });
  }

  async function stopRecordingAndTranscribe() {
    const recorder = mediaRecorderRef.current;
    const stream = recorder && recorder.stream;
    return new Promise((resolve) => {
      recorder.onstop = async () => {
        if (stream) stream.getTracks().forEach((t) => t.stop());
        const blob = new Blob(chunksRef.current, { type: recorder.mimeType || 'audio/webm' });
        chunksRef.current = [];
        mediaRecorderRef.current = null;
        setRecording(false);
        if (blob.size === 0) {
          resolve();
          return;
        }
        setLoading(true);
        try {
          const form = new FormData();
          form.append('audio', blob, 'voice.webm');
          const data = await apiUpload(`/api/dealer/stt?language=${voiceCfg.stt}`, form);
          if (data.text) setInput(data.text);
          else setError('No speech detected. Please try again.');
        } catch (err) {
          setError(err.message || 'Voice transcription failed.');
        } finally {
          setLoading(false);
          resolve();
        }
      };
      recorder.stop();
    });
  }

  async function startRecording() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) {
      setError('Voice recording is not supported in this browser.');
      return;
    }
    try {
      setError('');
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const recorder = new MediaRecorder(stream);
      chunksRef.current = [];
      recorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) chunksRef.current.push(e.data);
      };
      mediaRecorderRef.current = recorder;
      recorder.start();
      setRecording(true);
    } catch {
      setError('Microphone permission is needed for voice input.');
    }
  }

  async function toggleMic() {
    if (listening) {
      try { recognitionRef.current?.stop(); } catch { /* ignore */ }
      setListening(false);
      return;
    }
    if (recording) {
      await stopRecordingAndTranscribe();
      return;
    }
    setError('');

    if (fallbackOnly) {
      await startRecording();
      return;
    }

    const Recognition = getSpeechRecognition();
    try {
      const rec = new Recognition();
      rec.lang = voiceCfg.speech;
      rec.interimResults = false;
      rec.maxAlternatives = 1;
      rec.onresult = (event) => {
        const transcript = event.results?.[0]?.[0]?.transcript || '';
        if (transcript) setInput(transcript);
      };
      rec.onend = () => setListening(false);
      rec.onerror = (event) => {
        setListening(false);
        if (event.error === 'no-speech' || event.error === 'aborted') return;
        if (event.error === 'not-allowed' || event.error === 'service-not-allowed') {
          setError('Microphone permission was denied.');
          return;
        }
        setFallbackOnly(true);
        setError('Browser speech recognition failed. Press the mic again to record and transcribe.');
      };
      recognitionRef.current = rec;
      rec.start();
      setListening(true);
    } catch {
      setFallbackOnly(true);
      setError('Browser speech recognition failed. Press the mic again to record and transcribe.');
    }
  }

  function onSubmit(e) {
    e.preventDefault();
    sendMessage();
  }

  return (
    <div className="dchat-root">
      {open && (
        <section className="dchat-panel" aria-label="Dealer AI assistant">
          <header className="dchat-header">
            <div>
              <strong>AI Assistant</strong>
              <span className="dchat-sub">EN · اردو · Roman Urdu</span>
            </div>
            <div className="dchat-header-actions">
              <button
                type="button"
                className={`dchat-icon-btn${ttsOn ? ' active' : ''}`}
                title="Read replies aloud"
                aria-pressed={ttsOn}
                onClick={() => setTtsOn((v) => !v)}
              >
                {ttsOn ? '🔊' : '🔇'}
              </button>
              <button
                type="button"
                className="dchat-icon-btn"
                title="Close chat"
                aria-label="Close chat"
                onClick={() => setOpen(false)}
              >
                ✕
              </button>
            </div>
          </header>

          <div className="dchat-messages" ref={listRef}>
            {messages.length === 0 && (
              <div className="dchat-empty">
                <p>Ask about your landlords, properties, listings, inquiries, commissions, agreements, or dashboard.</p>
                <p className="muted">Apne landlords, properties, inquiries ya commissions ke baare mein poochhein.</p>
              </div>
            )}
            {messages.map((m, idx) => (
              <div key={idx} className={`dchat-msg ${m.role}`}>
                {m.content && <div className="dchat-bubble">{m.content}</div>}
                {Array.isArray(m.tool_results) && m.tool_results.length > 0 && (
                  <div className="dchat-tools">
                    {m.tool_results.map((r, i) => (
                      <ToolResultView key={i} result={r} />
                    ))}
                  </div>
                )}
                {m.pending_action && (
                  <div className="dchat-confirm">
                    <div className="dchat-confirm-title">Confirm action?</div>
                    <code className="dchat-confirm-code">{m.pending_action.description}</code>
                    <div className="dchat-confirm-btns">
                      <button
                        type="button"
                        className="btn btn-primary btn-small"
                        disabled={loading}
                        onClick={() => confirmAction(idx, m.pending_action)}
                      >
                        Confirm
                      </button>
                      <button
                        type="button"
                        className="btn btn-ghost btn-small"
                        disabled={loading}
                        onClick={() => cancelAction(idx)}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ))}
            {loading && (
              <div className="dchat-msg assistant">
                <div className="dchat-bubble dchat-typing">Thinking…</div>
              </div>
            )}
          </div>

          {error && <div className="dchat-error">{error}</div>}

          <form className="dchat-input-row" onSubmit={onSubmit}>
            <select
              className="dchat-voice-select"
              value={voiceLang}
              onChange={(e) => setVoiceLang(e.target.value)}
              title="Voice language"
              aria-label="Voice language"
            >
              {VOICE_LANGS.map((v) => (
                <option key={v.code} value={v.code}>{v.label}</option>
              ))}
            </select>
            <input
              type="text"
              className="dchat-input"
              placeholder="Ask in English, Urdu or Roman Urdu…"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={loading}
              maxLength={2000}
            />
            <button
              type="button"
              className={`dchat-mic${listening || recording ? ' active' : ''}`}
              onClick={toggleMic}
              disabled={loading}
              title={recording ? 'Stop and transcribe' : listening ? 'Stop listening' : 'Voice input'}
              aria-label="Voice input"
            >
              {recording ? '⏹' : listening ? '●' : '🎤'}
            </button>
            <button
              type="submit"
              className="dchat-send"
              disabled={loading || !input.trim()}
              aria-label="Send"
            >
              ➤
            </button>
          </form>
        </section>
      )}

      <button
        type="button"
        className="dchat-fab"
        onClick={() => setOpen((v) => !v)}
        aria-label="Open AI assistant"
        title="AI Assistant"
      >
        {open ? '✕' : '💬'}
      </button>
    </div>
  );
}
