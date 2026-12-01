/**
 * CareerVoiceEngine — Shared real-time voice conversation engine.
 *
 * Implements:
 * 1. Hardware AEC + Noise Suppression (`getUserMedia`) + Adaptive Speech-Band VAD
 *    (filters fans, keyboard clicks, desk thumps, and broadband ambient noise).
 * 2. Strict Turn-Taking (waits for sustained silence before handing the turn to AI;
 *    supports "natural" 1.2s and "thoughtful" 2.4s interview modes + manual handoff).
 * 3. Instant Barge-In (interrupts active TTS + aborts in-flight LLM stream when the user
 *    speaks mid-response, preserving what AI had spoken so far for natural continuation).
 * 4. Streaming sentence-by-sentence TTS queue with markdown cleanup.
 */
(function (root) {
  "use strict";

  const MODE_CONFIG = {
    natural: {
      label: "自然对话",
      silenceMs: 1200,
      onsetMs: 210,
      bargeInOnsetMs: 300,
    },
    thoughtful: {
      label: "面试思考",
      silenceMs: 2400,
      onsetMs: 230,
      bargeInOnsetMs: 340,
    },
  };

  function stripMarkdownForSpeech(raw) {
    if (!raw) return "";
    return String(raw)
      .replace(/```[\s\S]*?```/g, " 代码片段略 ")
      .replace(/`([^`]+)`/g, "$1")
      .replace(/!\[[^\]]*\]\([^)]*\)/g, "")
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/^\s{0,3}#{1,6}\s+/gm, "")
      .replace(/^\s*[-*+]\s+/gm, "")
      .replace(/^\s*\d+\.\s+/gm, "")
      .replace(/(\*\*|__|\*|_|~~)/g, "")
      .replace(/\|/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function extractCompleteSentences(buffer, flush = false) {
    const sentences = [];
    let rest = String(buffer || "");
    const splitter = /([。！？!?；;\n]+)/;
    while (rest.length) {
      const match = splitter.exec(rest);
      if (!match) break;
      const end = match.index + match[0].length;
      const chunk = rest.slice(0, end).trim();
      rest = rest.slice(end);
      const clean = stripMarkdownForSpeech(chunk);
      if (clean.length >= 2) sentences.push(clean);
    }
    if (flush && rest.trim()) {
      const tail = stripMarkdownForSpeech(rest);
      if (tail) sentences.push(tail);
      rest = "";
    }
    return { sentences, rest };
  }

  /**
   * Pure speech-band VAD frame evaluator (exported for unit tests & live analyser).
   *
   * @param {object} frame
   * @param {number} frame.rms - Root-mean-square amplitude in [0, 1]
   * @param {number} frame.zcr - Zero-crossing rate in [0, 1]
   * @param {number} frame.voiceBandRatio - Ratio of 250-3400Hz energy to total spectrum energy [0, 1]
   * @param {number} frame.noiseFloor - Adaptive ambient RMS floor
   * @param {boolean} frame.bargeInGuard - True while AI is speaking (stricter anti-bleed filter)
   * @param {boolean} frame.noiseFilterEnabled - Whether spectral/ZCR noise filtering is enabled
   */
  function evaluateVoiceFrame({
    rms,
    zcr,
    voiceBandRatio,
    noiseFloor = 0.008,
    bargeInGuard = false,
    noiseFilterEnabled = true,
  }) {
    const safeFloor = Math.max(0.004, Math.min(0.09, Number(noiseFloor) || 0.008));
    const minEnergy = bargeInGuard
      ? Math.max(0.022, safeFloor * 3.3)
      : Math.max(0.012, safeFloor * 2.4);
    const hasEnergy = rms >= minEnergy;
    if (!hasEnergy) {
      return {
        isSpeech: false,
        isFilteredNoise: false,
        nextNoiseFloor: safeFloor * 0.96 + rms * 0.04,
      };
    }
    if (!noiseFilterEnabled) {
      return {
        isSpeech: true,
        isFilteredNoise: false,
        nextNoiseFloor: safeFloor,
      };
    }
    const minVoiceBand = bargeInGuard ? 0.52 : 0.45;
    const zcrValid = zcr >= 0.014 && zcr <= 0.28;
    const bandValid = voiceBandRatio >= minVoiceBand;
    if (zcrValid && bandValid) {
      return {
        isSpeech: true,
        isFilteredNoise: false,
        nextNoiseFloor: safeFloor,
      };
    }
    // Non-speech sound (fan rumble, keyboard click, desk thump): filter out and gently adapt floor.
    return {
      isSpeech: false,
      isFilteredNoise: true,
      nextNoiseFloor: Math.min(0.09, safeFloor * 0.985 + rms * 0.015),
    };
  }

  function pickChineseVoice() {
    if (typeof window === "undefined" || !window.speechSynthesis) return null;
    const voices = window.speechSynthesis.getVoices?.() || [];
    if (!voices.length) return null;
    const zh = voices.filter((v) => /^zh/i.test(v.lang || ""));
    if (!zh.length) return null;
    const preferred = [
      /Xiaoxiao|Yunxi|Xiaoyi|Yunjian/i,
      /Natural|Neural|Online/i,
      /Google\s*普通话|Tingting|Sinji/i,
    ];
    for (const pattern of preferred) {
      const hit = zh.find((v) => pattern.test(v.name || ""));
      if (hit) return hit;
    }
    return zh[0];
  }

  class StreamingSpeechQueue {
    constructor({ rate = 1.02, onStart, onEnd, onSentence } = {}) {
      this.rate = rate;
      this.onStart = onStart || (() => {});
      this.onEnd = onEnd || (() => {});
      this.onSentence = onSentence || (() => {});
      this.buffer = "";
      this.queue = [];
      this.speaking = false;
      this.flushed = false;
      this.spokenParts = [];
      this.currentSentence = "";
      this.generation = 0;
      this._safetyTimer = null;
    }

    reset() {
      this.generation += 1;
      clearTimeout(this._safetyTimer);
      this._safetyTimer = null;
      this.buffer = "";
      this.queue = [];
      this.speaking = false;
      this.flushed = false;
      this.spokenParts = [];
      this.currentSentence = "";
      if (typeof window !== "undefined" && window.speechSynthesis) {
        try { window.speechSynthesis.cancel(); } catch (_) {}
      }
    }

    pushDelta(delta) {
      if (!delta) return;
      this.buffer += delta;
      const { sentences, rest } = extractCompleteSentences(this.buffer, false);
      this.buffer = rest;
      if (sentences.length) {
        this.queue.push(...sentences);
        this._pump();
      }
    }

    flush() {
      this.flushed = true;
      const { sentences, rest } = extractCompleteSentences(this.buffer, true);
      this.buffer = rest;
      if (sentences.length) this.queue.push(...sentences);
      if (!this.speaking && !this.queue.length) {
        this.onEnd(this.getSpokenText());
      } else {
        this._pump();
      }
    }

    speakFull(text) {
      this.reset();
      this.pushDelta(text);
      this.flush();
    }

    interrupt() {
      const spoken = this.getSpokenText();
      this.reset();
      return spoken;
    }

    getSpokenText() {
      return [...this.spokenParts, this.currentSentence].filter(Boolean).join(" ").trim();
    }

    isActive() {
      return this.speaking || this.queue.length > 0;
    }

    _pump() {
      if (this.speaking) return;
      if (!this.queue.length) {
        if (this.flushed) this.onEnd(this.getSpokenText());
        return;
      }
      const next = this.queue.shift();
      if (!next) {
        this._pump();
        return;
      }
      if (typeof window === "undefined" || !window.speechSynthesis || !window.SpeechSynthesisUtterance) {
        this.spokenParts.push(next);
        this.onSentence(next);
        this._pump();
        return;
      }
      const gen = this.generation;
      this.speaking = true;
      this.currentSentence = next;
      const utterance = new SpeechSynthesisUtterance(next);
      utterance.lang = "zh-CN";
      utterance.rate = this.rate;
      const voice = pickChineseVoice();
      if (voice) utterance.voice = voice;

      const finish = () => {
        if (gen !== this.generation) return;
        clearTimeout(this._safetyTimer);
        this._safetyTimer = null;
        if (this.currentSentence) {
          this.spokenParts.push(this.currentSentence);
          this.currentSentence = "";
        }
        this.speaking = false;
        this._pump();
      };

      utterance.onstart = () => {
        if (gen !== this.generation) return;
        this.onStart();
        this.onSentence(next);
      };
      utterance.onend = finish;
      utterance.onerror = finish;
      this._safetyTimer = setTimeout(() => {
        if (gen !== this.generation) return;
        try { window.speechSynthesis.cancel(); } catch (_) {}
        finish();
      }, Math.min(45000, 4500 + next.length * 280));
      try {
        window.speechSynthesis.speak(utterance);
      } catch (_) {
        finish();
      }
    }
  }

  class CareerVoiceSession {
    constructor(options = {}) {
      this.mode = MODE_CONFIG[options.mode] ? options.mode : "natural";
      this.noiseFilterEnabled = options.noiseFilterEnabled !== false;
      this.bargeInEnabled = options.bargeInEnabled !== false;
      this.ttsEnabled = options.ttsEnabled !== false;
      this.lang = options.lang || "zh-CN";

      this.onStateChange = options.onStateChange || (() => {});
      this.onLevel = options.onLevel || (() => {});
      this.onInterimTranscript = options.onInterimTranscript || (() => {});
      this.onUserUtterance = options.onUserUtterance || (() => {});
      this.onBargeIn = options.onBargeIn || (() => {});
      this.onNoiseFiltered = options.onNoiseFiltered || (() => {});
      this.onError = options.onError || (() => {});

      this.state = "idle"; // idle | listening | user_speaking | thinking | speaking | muted | error
      this.muted = false;
      this.active = false;
      this.stream = null;
      this.audioCtx = null;
      this.analyser = null;
      this.timeData = null;
      this.freqData = null;
      this.rafId = null;
      this.recognition = null;
      this.recognitionRestartTimer = null;

      this.noiseFloor = 0.008;
      this.speechOnsetAt = 0;
      this.speechStartedAt = 0;
      this.lastSpeechAt = 0;
      this.isUserSpeaking = false;
      this.filteredNoiseEvents = 0;
      this.lastNoiseEmitAt = 0;
      this.finalTranscript = "";
      this.interimTranscript = "";
      this.silenceTimer = null;
      this.pendingInterruption = null;

      this.speechQueue = new StreamingSpeechQueue({
        rate: options.rate || 1.03,
        onStart: () => {
          if (this.active && !this.muted && this.state !== "speaking") {
            this._setState("speaking");
          }
        },
        onEnd: () => {
          if (this.active && this.state === "speaking") {
            this._setState(this.muted ? "muted" : "listening");
          }
        },
      });
    }

    static isSupported() {
      return Boolean(
        typeof navigator !== "undefined" &&
        navigator.mediaDevices &&
        navigator.mediaDevices.getUserMedia
      );
    }

    static hasSpeechRecognition() {
      return Boolean(
        typeof window !== "undefined" &&
        (window.SpeechRecognition || window.webkitSpeechRecognition)
      );
    }

    setMode(mode) {
      if (!MODE_CONFIG[mode]) return;
      this.mode = mode;
      if (this.isUserSpeaking) this._armSilenceTimer();
    }

    setNoiseFilter(enabled) {
      this.noiseFilterEnabled = Boolean(enabled);
    }

    setBargeIn(enabled) {
      this.bargeInEnabled = Boolean(enabled);
    }

    setMuted(muted) {
      this.muted = Boolean(muted);
      if (this.stream) {
        this.stream.getAudioTracks().forEach((track) => {
          track.enabled = !this.muted;
        });
      }
      if (this.muted) {
        this._clearSilenceTimer();
        this.isUserSpeaking = false;
        this.speechOnsetAt = 0;
        if (this.state === "listening" || this.state === "user_speaking") {
          this._setState("muted");
        }
      } else if (this.active && this.state === "muted") {
        this._setState("listening");
      }
    }

    _setState(next) {
      if (this.state === next) return;
      this.state = next;
      this.onStateChange(next);
    }

    async start() {
      if (this.active) return;
      if (!CareerVoiceSession.isSupported()) {
        const message = "当前浏览器不支持麦克风访问，请使用 Chrome / Edge 本机或 HTTPS 访问。";
        this._setState("error");
        this.onError(message);
        throw new Error(message);
      }
      try {
        this.stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
            channelCount: 1,
          },
          video: false,
        });
      } catch (_) {
        const message = "无法访问麦克风，请检查浏览器麦克风权限。";
        this._setState("error");
        this.onError(message);
        throw new Error(message);
      }

      this.active = true;
      this.muted = false;
      this.noiseFloor = 0.008;
      this.filteredNoiseEvents = 0;
      this.finalTranscript = "";
      this.interimTranscript = "";
      this.pendingInterruption = null;

      this._setupAudioAnalyser();
      this._startRecognition();
      this._setState("listening");
      this._loop();
    }

    stop() {
      this.active = false;
      this._clearSilenceTimer();
      clearTimeout(this.recognitionRestartTimer);
      this.recognitionRestartTimer = null;
      if (this.rafId) {
        cancelAnimationFrame(this.rafId);
        this.rafId = null;
      }
      this.speechQueue.reset();
      this._stopRecognition();
      if (this.audioCtx) {
        this.audioCtx.close().catch(() => {});
        this.audioCtx = null;
      }
      this.analyser = null;
      if (this.stream) {
        this.stream.getTracks().forEach((track) => track.stop());
        this.stream = null;
      }
      this.isUserSpeaking = false;
      this.finalTranscript = "";
      this.interimTranscript = "";
      this.pendingInterruption = null;
      this._setState("idle");
      this.onLevel(0, new Array(16).fill(0));
    }

    beginThinking() {
      if (!this.active) return;
      this.speechQueue.reset();
      this._clearSilenceTimer();
      this.isUserSpeaking = false;
      this.speechOnsetAt = 0;
      this.finalTranscript = "";
      this.interimTranscript = "";
      this.onInterimTranscript("");
      this._setState("thinking");
    }

    pushAssistantDelta(delta) {
      if (!this.active || !this.ttsEnabled) return;
      this.speechQueue.pushDelta(delta);
    }

    finishAssistantStream(fallbackFullText = "") {
      if (!this.active) return;
      if (!this.ttsEnabled) {
        if (this.state === "thinking" || this.state === "speaking") {
          this._setState(this.muted ? "muted" : "listening");
        }
        return;
      }
      if (fallbackFullText && !this.speechQueue.isActive() && !this.speechQueue.getSpokenText() && !this.speechQueue.buffer) {
        this.speechQueue.pushDelta(fallbackFullText);
      }
      this.speechQueue.flush();
    }

    speakAssistantMessage(text) {
      if (!this.active) return;
      if (!this.ttsEnabled || !text) {
        this._setState(this.muted ? "muted" : "listening");
        return;
      }
      this._setState("speaking");
      this.speechQueue.speakFull(text);
    }

    /**
     * Trigger immediate barge-in (called either automatically by VAD or manually via button/Space).
     */
    triggerBargeIn(reason = "voice") {
      if (!this.active) return null;
      if (this.state !== "speaking" && this.state !== "thinking") return null;
      const spokenText = this.speechQueue.interrupt();
      this.pendingInterruption = {
        spokenText,
        reason,
        at: Date.now(),
      };
      this.onBargeIn({ spokenText, reason });
      if (!this.muted) {
        this._setState("user_speaking");
        this.isUserSpeaking = true;
        this.speechStartedAt = performance.now();
        this.lastSpeechAt = this.speechStartedAt;
        this._armSilenceTimer();
      } else {
        this._setState("muted");
      }
      return spokenText;
    }

    /**
     * Immediately hand the floor to AI (e.g. user presses Space or clicks "说完了" in thoughtful mode).
     */
    commitNow() {
      if (!this.active) return false;
      if (this.state === "speaking" || this.state === "thinking") {
        this.triggerBargeIn("manual");
        return false;
      }
      return this._commitUtterance();
    }

    _setupAudioAnalyser() {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx || !this.stream) return;
      try {
        this.audioCtx = new AudioCtx();
        const source = this.audioCtx.createMediaStreamSource(this.stream);
        this.analyser = this.audioCtx.createAnalyser();
        this.analyser.fftSize = 1024;
        this.analyser.smoothingTimeConstant = 0.72;
        source.connect(this.analyser);
        this.timeData = new Float32Array(this.analyser.fftSize);
        this.freqData = new Uint8Array(this.analyser.frequencyBinCount);
        this.audioCtx.resume().catch(() => {});
      } catch (_) {
        this.audioCtx = null;
        this.analyser = null;
      }
    }

    _startRecognition() {
      const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!Recognition) return;
      this._stopRecognition();
      const rec = new Recognition();
      rec.lang = this.lang;
      rec.continuous = true;
      rec.interimResults = true;
      rec.maxAlternatives = 1;

      rec.onresult = (event) => {
        if (!this.active || this.recognition !== rec || this.muted) return;
        let interim = "";
        let finalizedChunk = "";
        for (let i = event.resultIndex; i < event.results.length; i += 1) {
          const result = event.results[i];
          const text = (result[0]?.transcript || "").trim();
          if (!text) continue;
          if (result.isFinal) finalizedChunk += (finalizedChunk ? " " : "") + text;
          else interim += (interim ? " " : "") + text;
        }
        const combinedNow = [finalizedChunk, interim].filter(Boolean).join(" ").trim();
        if (!combinedNow) return;

        // Ignore echo bleed while AI is speaking unless barge-in is confirmed by VAD or strong utterance.
        if (this.state === "speaking" || this.state === "thinking") {
          if (!this.bargeInEnabled) return;
          // If ASR picks up >= 3 real characters AND VAD isn't dead silent, trigger barge-in.
          if (combinedNow.length >= 3 && this._lastRms >= Math.max(0.015, this.noiseFloor * 2.2)) {
            this.triggerBargeIn("voice");
          } else {
            return;
          }
        }

        if (finalizedChunk) {
          this.finalTranscript = [this.finalTranscript, finalizedChunk].filter(Boolean).join(" ").trim();
        }
        this.interimTranscript = interim;
        const live = [this.finalTranscript, this.interimTranscript].filter(Boolean).join(" ").trim();
        this.onInterimTranscript(live);
        this.isUserSpeaking = true;
        this.lastSpeechAt = performance.now();
        if (!this.speechStartedAt) this.speechStartedAt = this.lastSpeechAt;
        if (this.state === "listening") this._setState("user_speaking");
        this._armSilenceTimer();
      };

      rec.onerror = (event) => {
        if (this.recognition !== rec) return;
        if (event.error === "not-allowed" || event.error === "service-not-allowed") {
          this.onError("语音识别权限被拒绝，可改用下方文字输入。");
        }
      };

      rec.onend = () => {
        if (!this.active || this.recognition !== rec) return;
        clearTimeout(this.recognitionRestartTimer);
        this.recognitionRestartTimer = setTimeout(() => {
          if (this.active && this.recognition === rec) {
            try { rec.start(); } catch (_) {}
          }
        }, 180);
      };

      this.recognition = rec;
      try { rec.start(); } catch (_) {}
    }

    _stopRecognition() {
      const rec = this.recognition;
      this.recognition = null;
      if (rec) {
        rec.onresult = null;
        rec.onerror = null;
        rec.onend = null;
        try { rec.abort(); } catch (_) {}
      }
    }

    _computeAudioMetrics() {
      if (!this.analyser || !this.timeData || !this.freqData) {
        return { rms: 0, zcr: 0, voiceBandRatio: 0, bars: new Array(16).fill(0) };
      }
      this.analyser.getFloatTimeDomainData(this.timeData);
      this.analyser.getByteFrequencyData(this.freqData);

      let sumSq = 0;
      let crossings = 0;
      let prev = this.timeData[0];
      for (let i = 0; i < this.timeData.length; i += 1) {
        const sample = this.timeData[i];
        sumSq += sample * sample;
        if ((sample >= 0 && prev < 0) || (sample < 0 && prev >= 0)) crossings += 1;
        prev = sample;
      }
      const rms = Math.sqrt(sumSq / this.timeData.length);
      const zcr = crossings / this.timeData.length;

      const sampleRate = this.audioCtx?.sampleRate || 48000;
      const binHz = sampleRate / this.analyser.fftSize;
      const voiceStart = Math.max(1, Math.floor(250 / binHz));
      const voiceEnd = Math.min(this.freqData.length - 1, Math.ceil(3400 / binHz));
      let voiceEnergy = 0;
      let totalEnergy = 0;
      for (let i = 1; i < this.freqData.length; i += 1) {
        const v = this.freqData[i] / 255;
        const e = v * v;
        totalEnergy += e;
        if (i >= voiceStart && i <= voiceEnd) voiceEnergy += e;
      }
      const voiceBandRatio = totalEnergy > 1e-6 ? voiceEnergy / totalEnergy : 0;

      // 16 smooth visual spectrum bars sampled across speech band (150Hz - 4000Hz)
      const bars = [];
      const visStart = Math.max(1, Math.floor(150 / binHz));
      const visEnd = Math.min(this.freqData.length - 1, Math.ceil(4000 / binHz));
      const step = Math.max(1, Math.floor((visEnd - visStart) / 16));
      for (let b = 0; b < 16; b += 1) {
        let peak = 0;
        const from = visStart + b * step;
        const to = Math.min(visEnd, from + step);
        for (let j = from; j < to; j += 1) {
          if (this.freqData[j] > peak) peak = this.freqData[j];
        }
        bars.push(Math.min(1, peak / 210));
      }
      return { rms, zcr, voiceBandRatio, bars };
    }

    _loop() {
      if (!this.active) return;
      const now = performance.now();
      const cfg = MODE_CONFIG[this.mode] || MODE_CONFIG.natural;

      if (this.muted) {
        this.onLevel(0, new Array(16).fill(0));
        this.rafId = requestAnimationFrame(() => this._loop());
        return;
      }

      const { rms, zcr, voiceBandRatio, bars } = this._computeAudioMetrics();
      this._lastRms = rms;
      const bargeInGuard = this.state === "speaking" || this.state === "thinking";
      const result = evaluateVoiceFrame({
        rms,
        zcr,
        voiceBandRatio,
        noiseFloor: this.noiseFloor,
        bargeInGuard,
        noiseFilterEnabled: this.noiseFilterEnabled,
      });
      this.noiseFloor = result.nextNoiseFloor;

      // Visual level normalized nicely for UI orb
      const visualLevel = result.isFilteredNoise ? rms * 0.6 : Math.min(1, rms * 7.5);
      this.onLevel(visualLevel, result.isFilteredNoise ? bars.map((v) => v * 0.25) : bars);

      if (result.isFilteredNoise) {
        if (now - this.lastNoiseEmitAt > 900) {
          this.filteredNoiseEvents += 1;
          this.lastNoiseEmitAt = now;
          this.onNoiseFiltered(this.filteredNoiseEvents);
        }
        this.speechOnsetAt = 0;
      } else if (result.isSpeech) {
        if (!this.speechOnsetAt) this.speechOnsetAt = now;
        const onsetRequired = bargeInGuard ? cfg.bargeInOnsetMs : cfg.onsetMs;
        if (now - this.speechOnsetAt >= onsetRequired) {
          if (bargeInGuard) {
            if (this.bargeInEnabled) {
              this.triggerBargeIn("voice");
            }
          } else {
            this.isUserSpeaking = true;
            this.lastSpeechAt = now;
            if (!this.speechStartedAt) this.speechStartedAt = now;
            if (this.state === "listening") this._setState("user_speaking");
            this._armSilenceTimer();
          }
        }
      } else {
        this.speechOnsetAt = 0;
      }

      this.rafId = requestAnimationFrame(() => this._loop());
    }

    _clearSilenceTimer() {
      if (this.silenceTimer) {
        clearTimeout(this.silenceTimer);
        this.silenceTimer = null;
      }
    }

    _armSilenceTimer() {
      this._clearSilenceTimer();
      const cfg = MODE_CONFIG[this.mode] || MODE_CONFIG.natural;
      this.silenceTimer = setTimeout(() => {
        if (!this.active || !this.isUserSpeaking) return;
        const quietFor = performance.now() - this.lastSpeechAt;
        if (quietFor < cfg.silenceMs - 100) {
          this._armSilenceTimer();
          return;
        }
        this._commitUtterance();
      }, cfg.silenceMs);
    }

    _commitUtterance() {
      this._clearSilenceTimer();
      const text = [this.finalTranscript, this.interimTranscript].filter(Boolean).join(" ").trim();
      const durationMs = this.speechStartedAt ? Math.round(performance.now() - this.speechStartedAt) : 0;
      this.isUserSpeaking = false;
      this.speechOnsetAt = 0;
      this.speechStartedAt = 0;
      this.finalTranscript = "";
      this.interimTranscript = "";
      this.onInterimTranscript("");

      if (!text) {
        if (this.state === "user_speaking") {
          this._setState(this.muted ? "muted" : "listening");
        }
        return false;
      }

      const interruption = this.pendingInterruption;
      this.pendingInterruption = null;
      this.onUserUtterance({
        text,
        interrupted: Boolean(interruption),
        interruptedAssistantText: interruption?.spokenText || "",
        durationMs,
        filteredNoiseEvents: this.filteredNoiseEvents,
      });
      return true;
    }
  }

  const exported = {
    MODE_CONFIG,
    stripMarkdownForSpeech,
    extractCompleteSentences,
    evaluateVoiceFrame,
    StreamingSpeechQueue,
    CareerVoiceSession,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
  if (root) {
    root.CareerVoiceEngine = exported;
  }
})(typeof window !== "undefined" ? window : globalThis);
