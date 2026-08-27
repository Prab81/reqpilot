/**
 * Browser speech recognition — the capture path for deployments with no
 * server-side speech model.
 *
 * The local build transcribes with sherpa-onnx over a WebSocket. Neither the
 * library nor its models exist in a hosted deployment, so there the browser's
 * own recognizer produces the transcript and the finalized segments are posted
 * to the session over REST. Everything downstream — analysis, canvas, BRD,
 * backlog — is identical either way, because both paths end in the same stored
 * utterances.
 *
 * Two behaviours of the Web Speech API this smooths over:
 *  - It stops on its own every minute or so, and after any silence. A workshop
 *    runs for an hour, so a stop that the analyst did not ask for is restarted.
 *  - It reports times relative to each recognition run. The session clock is
 *    tracked here instead, and continues from where a reopened session left off.
 */

const RESTART_DELAY_MS = 250;
// A recognizer that dies repeatedly in quick succession is broken, not idle;
// restarting forever would spin and never tell the analyst anything.
const MAX_RAPID_RESTARTS = 8;
const RAPID_RESTART_WINDOW_MS = 10_000;

/** Errors the recognizer raises routinely and recovers from by restarting. */
const TRANSIENT_ERRORS = new Set(['no-speech', 'aborted', 'network']);

const FATAL_MESSAGES = {
  'not-allowed': 'Microphone access was blocked. Allow the microphone and start again.',
  'service-not-allowed': 'Speech recognition is not permitted in this browser or context.',
  'audio-capture': 'No microphone was found. Connect one and start again.',
  'language-not-supported': 'This browser cannot recognize the selected language.',
};

/** Whether this browser can transcribe without a server-side speech model. */
export function browserSpeechSupported(scope = typeof window !== 'undefined' ? window : undefined) {
  return Boolean(scope && (scope.SpeechRecognition || scope.webkitSpeechRecognition));
}

/** A human-readable reason the browser cannot capture speech, or ''. */
export function browserSpeechUnavailableReason(scope = typeof window !== 'undefined' ? window : undefined) {
  if (browserSpeechSupported(scope)) return '';
  if (!scope) return 'Speech recognition needs a browser.';
  const secure = scope.isSecureContext !== false;
  if (!secure) {
    return 'Speech recognition needs a secure (https) connection.';
  }
  return 'This browser has no built-in speech recognition. Chrome or Edge on the desktop does.';
}

export class BrowserSpeech {
  /**
   * @param {object} handlers
   * @param {(text: string) => void} handlers.onPartial   interim text, replaced as it firms up
   * @param {(segment: {text: string, t0: number, t1: number}) => void} handlers.onFinal
   * @param {(message: string, fatal: boolean) => void} handlers.onError
   * @param {number} handlers.startSeconds  session clock to continue from
   * @param {string} handlers.lang
   */
  constructor({ onPartial, onFinal, onError, startSeconds = 0, lang = 'en-US' } = {}) {
    this.onPartial = onPartial || (() => {});
    this.onFinal = onFinal || (() => {});
    this.onError = onError || (() => {});
    this.lang = lang;
    this.state = 'idle';
    this.baseSeconds = Math.max(0, Number(startSeconds) || 0);
    this.elapsedBefore = 0;
    this.runStartedAt = null;
    this.segmentStart = null;
    this.recognition = null;
    this.restarts = [];
    this.restartTimer = null;
  }

  /** Seconds since the session began, including any earlier sitting. */
  clock() {
    const running = this.runStartedAt === null ? 0 : Date.now() - this.runStartedAt;
    return this.baseSeconds + (this.elapsedBefore + running) / 1000;
  }

  start() {
    if (this.state === 'recording') return;
    if (!browserSpeechSupported()) {
      this.onError(browserSpeechUnavailableReason(), true);
      return;
    }
    this.state = 'recording';
    this.runStartedAt = Date.now();
    this._open();
  }

  pause() {
    if (this.state !== 'recording') return;
    this.state = 'paused';
    this.elapsedBefore += Date.now() - this.runStartedAt;
    this.runStartedAt = null;
    this._close();
  }

  resume() {
    if (this.state !== 'paused') return;
    this.state = 'recording';
    this.runStartedAt = Date.now();
    this._open();
  }

  stop() {
    if (this.state === 'idle') return;
    if (this.state === 'recording' && this.runStartedAt !== null) {
      this.elapsedBefore += Date.now() - this.runStartedAt;
    }
    this.state = 'idle';
    this.runStartedAt = null;
    this._close();
  }

  // -- recognizer plumbing ---------------------------------------------------

  _open() {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    const recognition = new Recognition();
    recognition.lang = this.lang;
    recognition.continuous = true;
    recognition.interimResults = true;
    recognition.maxAlternatives = 1;

    recognition.onresult = (event) => this._handleResult(event);
    recognition.onerror = (event) => this._handleError(event);
    recognition.onend = () => {
      // Only a stop the analyst asked for ends capture; anything else is the
      // API's own idle timeout and is restarted.
      if (this.state === 'recording') this._scheduleRestart();
    };
    this.recognition = recognition;
    try {
      recognition.start();
    } catch (error) {
      // Calling start() twice throws; the running recognizer is what we wanted.
      if (error?.name !== 'InvalidStateError') {
        this.onError(error?.message || 'Speech recognition could not start.', true);
        this.state = 'idle';
      }
    }
  }

  _close() {
    window.clearTimeout(this.restartTimer);
    this.restartTimer = null;
    const recognition = this.recognition;
    this.recognition = null;
    if (!recognition) return;
    recognition.onresult = null;
    recognition.onerror = null;
    recognition.onend = null;
    try {
      recognition.stop();
    } catch { /* already stopped */ }
  }

  _scheduleRestart() {
    const now = Date.now();
    this.restarts = this.restarts.filter((at) => now - at < RAPID_RESTART_WINDOW_MS);
    this.restarts.push(now);
    if (this.restarts.length > MAX_RAPID_RESTARTS) {
      this.state = 'idle';
      this._close();
      this.onError('Speech recognition kept stopping. Reload the page and start again.', true);
      return;
    }
    this.restartTimer = window.setTimeout(() => {
      if (this.state === 'recording') this._open();
    }, RESTART_DELAY_MS);
  }

  _handleResult(event) {
    let interim = '';
    for (let index = event.resultIndex; index < event.results.length; index += 1) {
      const result = event.results[index];
      const text = String(result[0]?.transcript || '').trim();
      if (!text) continue;
      if (this.segmentStart === null) this.segmentStart = this.clock();
      if (result.isFinal) {
        const t0 = this.segmentStart;
        this.segmentStart = null;
        this.onFinal({ text, t0, t1: Math.max(t0, this.clock()) });
      } else {
        interim = interim ? `${interim} ${text}` : text;
      }
    }
    if (interim) this.onPartial(interim);
  }

  _handleError(event) {
    const code = String(event?.error || '');
    if (TRANSIENT_ERRORS.has(code)) return;  // onend restarts us
    const message = FATAL_MESSAGES[code] || `Speech recognition failed (${code || 'unknown'}).`;
    this.state = 'idle';
    this._close();
    this.onError(message, true);
  }
}

/**
 * Buffer finalized segments and post them in batches.
 *
 * One request per spoken sentence would be a request every few seconds for an
 * hour. Batching on a short timer keeps the transcript close to live while
 * leaving the server one call to handle, and a flush is forced when the buffer
 * grows so a long uninterrupted stretch is never held back.
 */
export class UtteranceSink {
  constructor({ send, onError, intervalMs = 4000, maxBuffered = 20 } = {}) {
    this.send = send;
    this.onError = onError || (() => {});
    this.intervalMs = intervalMs;
    this.maxBuffered = maxBuffered;
    this.buffer = [];
    this.timer = null;
    this.inFlight = false;
  }

  add(segment) {
    this.buffer.push(segment);
    if (this.buffer.length >= this.maxBuffered) {
      this.flush();
      return;
    }
    if (this.timer === null) {
      this.timer = window.setTimeout(() => this.flush(), this.intervalMs);
    }
  }

  async flush({ analyze = true } = {}) {
    window.clearTimeout(this.timer);
    this.timer = null;
    if (this.inFlight || !this.buffer.length) return null;
    const batch = this.buffer;
    this.buffer = [];
    this.inFlight = true;
    try {
      return await this.send(batch, { analyze });
    } catch (error) {
      // Nothing spoken may be lost to a failed request: put it back in front
      // of anything captured while the request was in flight.
      this.buffer = batch.concat(this.buffer);
      this.onError(error);
      return null;
    } finally {
      this.inFlight = false;
    }
  }

  get pending() {
    return this.buffer.length;
  }
}
