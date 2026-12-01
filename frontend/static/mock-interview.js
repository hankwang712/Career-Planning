(() => {
  const byId = (id) => document.getElementById(id);
  const workspace = byId("mock-interview");
  const app = byId("miApp");
  const api = app.dataset.api;
  const dimensions = JSON.parse(app.dataset.dimensions);
  const serverAsr = app.dataset.serverAsr === "1";
  const views = { setup: byId("miSetup"), room: byId("miRoom"), report: byId("miReport"), history: byId("miHistory") };
  const titles = { setup: "面试练习", room: "面试间", report: "面试复盘", history: "练习记录" };
  const goalLabels = { quick: "快速模拟", explore: "职业探索", mock: "目标岗位", project: "经历深挖", case: "场景实战" };
  const setupForm = byId("miSetupForm");
  const goalButtons = [...app.querySelectorAll("[data-goal]")];
  let selectedGoal = null;
  let studio = {};
  let studioRequest = 0;
  const CAPABILITY_LABELS = {
    supported: "已有证据支持",
    partial: "部分支持",
    evidence_missing: "待补原始证据",
    confirmed_gap: "已确认差距",
    unknown: "暂无法判断",
  };
  const EVIDENCE_LABELS = {
    missing: "未提交成果",
    self_reported: "本人自述",
    artifact_submitted: "已提交待核验",
    artifact_verified: "成果已核验",
    returned_for_revision: "已退回补充",
    verification_failed: "核验未通过",
  };
  const tabs = [...app.querySelectorAll("[data-view]")];
  const field = byId("miAnswer");
  const answerForm = byId("miAnswerForm");
  const recordButton = byId("miRecord");
  const camera = byId("miCamera");
  const asr = byId("miAsr");
  const preview = byId("miDevicePreview");
  const voiceStage = byId("miVoiceStage");
  const voiceOrb = byId("miVoiceOrb");
  const voiceBars = [...(byId("miVoiceBars")?.querySelectorAll("span") || [])];
  const voiceFeed = byId("miVoiceFeed");
  const voiceContext = byId("miVoiceContext");
  const voiceLiveCaption = byId("miVoiceLiveCaption");
  const voiceNoiseMeta = byId("miVoiceNoiseMeta");
  const voiceToggle = byId("miVoiceToggle");
  const voiceTurnAction = byId("miVoiceTurnAction");
  const voiceMute = byId("miVoiceMute");
  const noiseToggle = byId("miNoiseToggle");
  const modeButtons = [...app.querySelectorAll("[data-voice-mode]")];
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  let interview, busy, stream, recorder, recognition, draft, draftUrl, timer, speaking;
  let seconds = 0;
  let segments = [];
  let activeSince = 0;
  let continuous = false;
  let deviceVersion = 0;
  let meter, delivery;
  let voiceSession = null;
  let voiceMode = "thoughtful";
  let voiceNoiseFilter = true;
  let voiceTurnController = null;
  let voiceTurnBusy = false;
  let pendingSession = new URLSearchParams(window.location.search).get("session");

  const VOICE_STATE_LABELS = {
    idle: "语音待机",
    listening: "正在聆听 · 说完自动回应",
    user_speaking: "正在听你说…",
    thinking: "面试官思考中…",
    speaking: "面试官回应中 · 随时开口可打断",
    muted: "麦克风已静音",
    error: "麦克风暂不可用",
  };
  const VOICE_SIGNAL_LABELS = {
    evidence: "✓ 可沉淀证据",
    probe: "⚠ 待深挖",
    counterpoint: "💡 独立见解",
  };

  function workspaceVisible() {
    return !workspace.classList.contains("hidden");
  }

  function el(tag, content, className) {
    const node = document.createElement(tag);
    if (content !== undefined) node.textContent = content;
    if (className) node.className = className;
    return node;
  }

  function button(label, action, className = "mi-button mi-secondary") {
    const node = el("button", label, className);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  }

  function notice(message, error = false) {
    const node = byId("miNotice");
    node.textContent = message;
    node.hidden = !message;
    node.toggleAttribute("data-error", error);
    if (error) node.scrollIntoView({ block: "nearest" });
  }

  function deviceStatus(message) {
    const node = byId("miDeviceStatus");
    node.textContent = message;
    node.hidden = !message;
  }

  async function request(path = "", method = "GET", data, base = api) {
    const headers = method === "GET" ? {} : await window.CareerAuth.headers();
    let body = data;
    if (data && !(data instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(data);
    }
    const response = await fetch(base + path, { method, headers, body, cache: "no-store" });
    if (response.status === 204) return null;
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.message || "请求失败，请重试。");
    return result;
  }

  async function perform(message, action) {
    if (busy) return;
    busy = true;
    app.setAttribute("aria-busy", "true");
    const controls = [...app.querySelectorAll("button:not(:disabled)")];
    controls.forEach((control) => { control.disabled = true; });
    notice(message);
    try {
      await action();
      notice("");
    } catch (error) {
      notice(error.message, true);
    } finally {
      controls.forEach((control) => { control.disabled = false; });
      busy = false;
      app.removeAttribute("aria-busy");
      updateDevices();
    }
  }

  function show(name) {
    for (const [key, view] of Object.entries(views)) view.hidden = key !== name;
    const title = byId("miTitle");
    title.textContent = titles[name];
    for (const tab of tabs) {
      if (tab.dataset.view === name) tab.setAttribute("aria-current", "page");
      else tab.removeAttribute("aria-current");
    }
    const url = new URL(window.location.href);
    if (name === "room" || name === "report") url.searchParams.set("session", interview.id);
    else url.searchParams.delete("session");
    window.history.replaceState(null, "", url);
    if (workspaceVisible()) title.focus({ preventScroll: true });
  }

  function setVoiceVisualState(stateName) {
    if (voiceStage) voiceStage.dataset.voiceState = stateName || "idle";
    const status = byId("miInterviewerStatus");
    if (status) {
      status.textContent = voiceSession?.active
        ? (VOICE_STATE_LABELS[stateName] || "语音对话中")
        : (recorder ? "正在录制" : "语音待机");
    }
    const active = Boolean(voiceSession?.active);
    if (voiceToggle) {
      voiceToggle.textContent = active ? "结束语音" : "开启语音对话";
      voiceToggle.className = active ? "mi-button mi-secondary" : "mi-button mi-primary";
    }
    if (voiceMute) {
      voiceMute.hidden = !active;
      voiceMute.textContent = voiceSession?.muted ? "取消静音" : "静音";
    }
    if (voiceTurnAction) {
      voiceTurnAction.hidden = !active || voiceSession?.muted;
      voiceTurnAction.textContent = (stateName === "speaking" || stateName === "thinking") ? "打断 AI" : "说完了";
    }
  }

  function renderVoiceContext() {
    if (!voiceContext || !interview) return;
    const chips = [
      interview.setup?.role,
      interview.setup?.company,
      interview.setup?.style,
      interview.has_resume ? "已绑定简历" : "",
      interview.setup?.jd ? "已绑定 JD" : "",
    ].filter(Boolean);
    voiceContext.replaceChildren(...chips.map((label) => el("span", label, "mi-ctx-chip")));
  }

  function renderVoiceFeed() {
    if (!voiceFeed || !interview?.current) return;
    const turns = interview.voice_turns?.[interview.current] || [];
    voiceFeed.replaceChildren();
    voiceFeed.hidden = !turns.length;
    if (!turns.length) return;
    for (const turn of turns) {
      const wrap = el("div", undefined, `mi-vturn ${turn.role === "user" ? "user" : "assistant"}`);
      if (turn.role === "user" && turn.interrupted) {
        wrap.append(el("span", "打断补充", "mi-vturn-meta"));
      }
      wrap.append(el("p", turn.text, "mi-vturn-bubble"));
      if (Array.isArray(turn.signals) && turn.signals.length) {
        const sigRow = el("div", undefined, "mi-vturn-signals");
        for (const sig of turn.signals) {
          const prefix = VOICE_SIGNAL_LABELS[sig.type] || "信号";
          const detail = sig.note || sig.quote || "";
          const badge = el("span", detail ? `${prefix} · ${detail}` : prefix, "mi-vsignal");
          badge.dataset.type = sig.type || "probe";
          if (sig.quote) badge.title = `原话：“${sig.quote}”`;
          sigRow.append(badge);
        }
        wrap.append(sigRow);
      }
      voiceFeed.append(wrap);
    }
    voiceFeed.scrollTop = voiceFeed.scrollHeight;
  }

  function appendVoiceTextToAnswer(text) {
    if (!text) return;
    field.value = [field.value.trimEnd(), text].filter(Boolean).join("\n").slice(0, field.maxLength);
  }

  function stopVoiceDialogue() {
    if (voiceTurnController) {
      voiceTurnController.abort();
      voiceTurnController = null;
    }
    voiceTurnBusy = false;
    if (voiceSession) {
      voiceSession.stop();
      voiceSession = null;
    }
    if (voiceLiveCaption) {
      voiceLiveCaption.textContent = "";
      voiceLiveCaption.hidden = true;
    }
    if (voiceNoiseMeta) {
      voiceNoiseMeta.textContent = "";
      voiceNoiseMeta.hidden = true;
    }
    if (voiceOrb) voiceOrb.style.setProperty("--voice-level", "0");
    for (const bar of voiceBars) bar.style.height = "4px";
    setVoiceVisualState("idle");
  }

  async function handleVoiceUtterance(utterance) {
    if (!interview?.current || !voiceSession?.active) return;
    const sid = interview.id;
    const qid = interview.current;
    appendVoiceTextToAnswer(utterance.text);

    // Optimistically show the user's bubble immediately
    interview.voice_turns = interview.voice_turns || {};
    interview.voice_turns[qid] = [...(interview.voice_turns[qid] || []), {
      role: "user",
      text: utterance.text,
      interrupted: utterance.interrupted,
      signals: [],
    }];
    renderVoiceFeed();

    if (voiceTurnController) voiceTurnController.abort();
    const controller = new AbortController();
    voiceTurnController = controller;
    voiceTurnBusy = true;
    voiceSession.beginThinking();

    try {
      const headers = await window.CareerAuth.headers();
      headers["Content-Type"] = "application/json";
      const response = await fetch(`${api}/${sid}/voice-turn`, {
        method: "POST",
        headers,
        signal: controller.signal,
        cache: "no-store",
        body: JSON.stringify({
          question_id: qid,
          user_text: utterance.text,
          interrupted: utterance.interrupted,
          interrupted_assistant_text: utterance.interruptedAssistantText || "",
        }),
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.message || "语音对话回应失败，请稍后重试。");
      if (voiceTurnController !== controller || !voiceSession?.active || interview?.current !== qid) return;
      if (result.session) interview = result.session;
      renderVoiceFeed();
      voiceSession.speakAssistantMessage(result.reply);
      if (result.ready_to_advance) {
        notice("本题核心要点已展开，可点击“提交本题”进入下一题，或继续语音补充。");
      }
    } catch (error) {
      if (error.name === "AbortError") return;
      notice(error.message || "语音对话暂不可用，可继续文字作答。", true);
      if (voiceSession?.active) setVoiceVisualState(voiceSession.muted ? "muted" : "listening");
    } finally {
      if (voiceTurnController === controller) {
        voiceTurnController = null;
        voiceTurnBusy = false;
      }
    }
  }

  async function startVoiceDialogue() {
    if (!interview?.current || views.room.hidden) return;
    if (!window.CareerVoiceEngine) {
      notice("语音引擎加载失败，请刷新页面后重试。", true);
      return;
    }
    if (recorder) await stopRecording();
    endSpeech();
    releaseStream();

    const session = new window.CareerVoiceEngine.CareerVoiceSession({
      mode: voiceMode,
      noiseFilterEnabled: voiceNoiseFilter,
      bargeInEnabled: true,
      onStateChange: (nextState) => setVoiceVisualState(nextState),
      onLevel: (level, bars) => {
        if (voiceOrb) voiceOrb.style.setProperty("--voice-level", String(Number(level || 0).toFixed(3)));
        for (let i = 0; i < voiceBars.length; i += 1) {
          const val = bars[i] || 0;
          voiceBars[i].style.height = `${Math.round(4 + val * 20)}px`;
        }
      },
      onInterimTranscript: (text) => {
        if (!voiceLiveCaption) return;
        voiceLiveCaption.textContent = text ? `“${text}”` : "";
        voiceLiveCaption.hidden = !text;
      },
      onBargeIn: () => {
        if (voiceTurnController) {
          voiceTurnController.abort();
          voiceTurnController = null;
          voiceTurnBusy = false;
        }
        const status = byId("miInterviewerStatus");
        if (status) status.textContent = "已打断 · 请说出你的想法";
      },
      onNoiseFiltered: (count) => {
        if (!voiceNoiseMeta) return;
        voiceNoiseMeta.textContent = `已过滤杂音 ${count} 次`;
        voiceNoiseMeta.hidden = false;
      },
      onUserUtterance: (utterance) => void handleVoiceUtterance(utterance),
      onError: (msg) => notice(msg, true),
    });

    voiceSession = session;
    try {
      await session.start();
      if (!window.CareerVoiceEngine.CareerVoiceSession.hasSpeechRecognition()) {
        notice("当前浏览器不支持实时语音识别，可使用下方文字作答或本地录制。", true);
      } else {
        notice("");
      }
      const existingTurns = interview.voice_turns?.[interview.current] || [];
      if (!existingTurns.length) {
        const qText = byId("miQuestionText").textContent;
        if (qText) session.speakAssistantMessage(qText);
      }
    } catch (_) {
      voiceSession = null;
      setVoiceVisualState("idle");
    }
  }

  function endSpeech() {
    speaking?.();
    window.speechSynthesis?.cancel();
  }

  function speak(text) {
    if (voiceSession?.active) {
      voiceSession.speakAssistantMessage(text);
      return Promise.resolve();
    }
    endSpeech();
    return new Promise((resolve) => {
      if (!window.speechSynthesis || !window.SpeechSynthesisUtterance) {
        resolve();
        return;
      }
      const utterance = new SpeechSynthesisUtterance(text);
      const status = byId("miInterviewerStatus");
      utterance.lang = "zh-CN";
      utterance.rate = 0.98;
      const timeout = window.setTimeout(() => {
        done();
        window.speechSynthesis.cancel();
      }, Math.min(65000, 6000 + text.length * 250));
      function done() {
        if (speaking !== done) return;
        clearTimeout(timeout);
        if (!voiceSession?.active) {
          if (voiceStage) voiceStage.dataset.voiceState = "idle";
          if (!recorder && status) status.textContent = "语音待机";
        }
        speaking = null;
        resolve();
      }
      speaking = done;
      utterance.onstart = () => {
        if (speaking !== done) return;
        if (voiceStage) voiceStage.dataset.voiceState = "speaking";
        if (status) status.textContent = "正在提问";
      };
      utterance.onend = done;
      utterance.onerror = done;
      window.speechSynthesis.speak(utterance);
    });
  }

  function clearDraft() {
    field.value = "";
    draft = null;
    seconds = 0;
    segments = [];
    delivery = null;
    if (draftUrl) URL.revokeObjectURL(draftUrl);
    draftUrl = null;
    byId("miDraftPlayback").replaceChildren();
    byId("miDraftPlayback").hidden = true;
    byId("miDiscard").hidden = true;
    byId("miTimer").hidden = true;
  }

  function releaseStream() {
    deviceVersion += 1;
    stream?.getTracks().forEach((track) => track.stop());
    stream = null;
    preview.srcObject = null;
    preview.hidden = true;
  }

  function exitRoom() {
    continuous = false;
    stopVoiceDialogue();
    endSpeech();
    stopRecording(true);
    clearDraft();
    releaseStream();
    deviceStatus("");
  }

  async function checkDevices() {
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      throw new Error("浏览器无法录制，请使用本机地址或 HTTPS，也可以继续文字作答。");
    }
    if (stream?.active && Boolean(stream.getVideoTracks().length) === camera.checked) return;
    releaseStream();
    const version = deviceVersion;
    const devices = await navigator.mediaDevices.getUserMedia({
      audio: true,
      video: camera.checked ? { width: { ideal: 640 }, height: { ideal: 360 } } : false,
    }).catch(() => { throw new Error("无法使用录制设备。请检查权限、连接和摄像头开关。"); });
    if (!workspaceVisible() || views.room.hidden || version !== deviceVersion) {
      devices.getTracks().forEach((track) => track.stop());
      return;
    }
    stream = devices;
    if (stream.getVideoTracks().length) {
      preview.srcObject = stream;
      preview.hidden = false;
    }
    deviceStatus(camera.checked ? "麦克风和摄像头已就绪" : "麦克风已就绪");
  }

  function elapsed() {
    return seconds + (activeSince ? (performance.now() - activeSince) / 1000 : 0);
  }

  function startMeter() {
    if (!window.AudioContext) return;
    let context;
    try {
      context = new AudioContext();
      const analyser = context.createAnalyser();
      analyser.fftSize = 1024;
      context.createMediaStreamSource(stream).connect(analyser);
      const values = new Float32Array(analyser.fftSize);
      meter = { context, analyser, values, voice: false, quietAt: null, pauses: 0, seconds: 0 };
      context.resume().catch(() => {});
    } catch {
      context?.close().catch(() => {});
    }
  }

  function sampleMeter() {
    if (!meter || meter.context.state !== "running" || recorder.state !== "recording") return;
    meter.analyser.getFloatTimeDomainData(meter.values);
    const power = meter.values.reduce((sum, value) => sum + value * value, 0) / meter.values.length;
    if (power < 0.00025) {
      if (meter.voice && meter.quietAt === null) meter.quietAt = elapsed();
      return;
    }
    if (meter.quietAt !== null) {
      const length = elapsed() - meter.quietAt;
      if (length >= 1) {
        meter.pauses += 1;
        meter.seconds += length;
      }
    }
    meter.voice = true;
    meter.quietAt = null;
  }

  function endMeter() {
    if (!meter) return;
    if (meter.voice) delivery = { pauses: meter.pauses, seconds: Math.round(meter.seconds * 10) / 10 };
    meter.context.close().catch(() => {});
    meter = null;
  }

  function beginRecognition() {
    if (!asr.checked || !Recognition) return;
    const current = new Recognition();
    current.lang = "zh-CN";
    current.continuous = true;
    let speechAt = null;
    current.onspeechstart = () => { speechAt = elapsed(); };
    current.onresult = (event) => {
      if (recognition !== current) return;
      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        if (!event.results[i].isFinal) continue;
        const text = event.results[i][0].transcript.trim();
        field.value = [field.value.trimEnd(), text].filter(Boolean).join("\n").slice(0, field.maxLength);
        if (text && speechAt !== null) segments.push({ text, at: speechAt });
        speechAt = null;
      }
    };
    current.onerror = () => {
      if (recognition === current) deviceStatus("转写暂不可用，录制仍在进行。可在答题框补充文本。");
    };
    recognition = current;
    try {
      current.start();
    } catch {
      recognition = null;
      deviceStatus("转写暂不可用，请在答题框补充文本。");
    }
  }

  function endRecognition() {
    recognition?.abort();
    recognition = null;
  }

  function updateDevices() {
    const recording = Boolean(recorder);
    const stopped = recorder?.state === "inactive";
    byId("miPause").hidden = !recording || stopped;
    byId("miPause").textContent = recorder?.state === "paused" ? "继续录制" : "暂停";
    recordButton.textContent = recording ? "停止录制" : interview?.setup.mode === "连续面试" && !continuous ? "开始连续录制" : "开始录制";
    recordButton.disabled = Boolean(busy || stopped || draft);
    byId("miCheck").disabled = Boolean(busy || recording);
    camera.disabled = Boolean(recording || busy);
    asr.disabled = Boolean(recording || busy || (!Recognition && !serverAsr));
    byId("miSpeak").disabled = Boolean(busy || recording || !window.speechSynthesis);
    byId("miSubmit").disabled = Boolean(busy || recording);
    byId("miFinish").disabled = Boolean(busy || recording || !interview?.answered);
    if (!voiceSession?.active) {
      byId("miInterviewerStatus").textContent = recording ? "正在录制" : "语音待机";
      if (voiceStage) voiceStage.dataset.voiceState = recording ? "user_speaking" : "idle";
    }
  }

  function player(mime, src) {
    const media = el(mime.startsWith("video/") ? "video" : "audio", undefined, "mi-player");
    media.controls = true;
    media.preload = "metadata";
    media.playsInline = true;
    media.src = src;
    return media;
  }

  function tick() {
    const total = Math.floor(elapsed());
    const label = byId("miTimer");
    label.textContent = `${recorder.state === "paused" ? "已暂停" : "录制中"} · ${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
    label.hidden = false;
    sampleMeter();
    if (total >= 180) {
      const advance = continuous;
      stopRecording().then(() => {
        if (advance && continuous && (draft || field.value.trim())) answerForm.requestSubmit();
      });
    }
  }

  async function startRecording() {
    await checkDevices();
    if (!workspaceVisible() || views.room.hidden || !stream?.active || recorder || draft) return;
    endSpeech();
    const current = new MediaRecorder(stream, { audioBitsPerSecond: 64000, videoBitsPerSecond: 450000 });
    const parts = [];
    seconds = 0;
    delivery = null;
    activeSince = performance.now();
    recorder = current;
    current.ondataavailable = (event) => { if (event.data.size) parts.push(event.data); };
    current.onstop = () => {
      if (recorder !== current) return;
      recorder = null;
      const blob = new Blob(parts, { type: current.mimeType || parts[0]?.type });
      if (blob.size) {
        draft = blob;
        draftUrl = URL.createObjectURL(blob);
        byId("miDraftPlayback").replaceChildren(player(blob.type, draftUrl));
        byId("miDraftPlayback").hidden = false;
        byId("miDiscard").hidden = false;
      }
      byId("miTimer").hidden = true;
      updateDevices();
    };
    current.onerror = () => {
      if (recorder !== current) return;
      stopRecording(true);
      deviceStatus("录制中断，请重试或继续使用文字作答。");
    };
    try {
      current.start(1000);
    } catch (error) {
      recorder = null;
      activeSince = 0;
      throw error;
    }
    beginRecognition();
    startMeter();
    timer = window.setInterval(tick, 250);
    tick();
    updateDevices();
  }

  function stopRecording(discard = false) {
    const current = recorder;
    if (!current) return Promise.resolve();
    seconds = elapsed();
    activeSince = 0;
    clearInterval(timer);
    endMeter();
    if (discard) {
      recorder = null;
      endRecognition();
      if (current.state !== "inactive") current.stop();
      updateDevices();
      return Promise.resolve();
    }
    try { recognition?.stop(); } catch { endRecognition(); }
    const stopped = new Promise((resolve) => {
      current.addEventListener("stop", resolve, { once: true });
      const finishingRecognition = recognition;
      if (finishingRecognition) window.setTimeout(() => {
        if (recognition === finishingRecognition) endRecognition();
      }, 900);
    });
    if (current.state !== "inactive") current.stop();
    updateDevices();
    return stopped;
  }

  async function beginContinuous() {
    if (busy || continuous || recorder) return;
    recordButton.disabled = true;
    const id = interview.current;
    try {
      await checkDevices();
      if (views.room.hidden || interview.current !== id) return;
      continuous = true;
      await speak(byId("miQuestionText").textContent);
      if (continuous && interview.current === id && !views.room.hidden) await startRecording();
    } catch (error) {
      continuous = false;
      deviceStatus(error.message || "录制暂不可用，请使用文字作答。");
    } finally {
      updateDevices();
    }
  }

  function renderRoom(focusQuestion = false) {
    const q = interview.questions.find((item) => item.id === interview.current);
    if (!q) return;
    byId("miQuestionLabel").textContent = q.parent ? "面试官追问" : `第 ${interview.questions.filter((item) => !item.parent).indexOf(q) + 1} 题 · ${q.category}`;
    byId("miQuestionText").textContent = q.text;
    renderCaseMaterial(byId("miCaseMaterial"));
    byId("miGuide").hidden = !interview.retry_of?.guide;
    byId("miGuideText").textContent = interview.retry_of?.guide || "";
    byId("miProgress").max = interview.total;
    byId("miProgress").value = interview.answered;
    const list = byId("miQuestionList");
    list.replaceChildren(...interview.questions.map((item) => {
      const status = interview.answers[item.id] ? "✓ " : "";
      const node = el("li", `${status}${item.parent ? "追问 · " : ""}${item.text}`);
      if (item.parent) node.dataset.followup = "";
      if (item.id === q.id) node.setAttribute("aria-current", "step");
      return node;
    }));
    show("room");
    renderVoiceContext();
    renderVoiceFeed();
    if (voiceSession?.active && q.text) {
      const existingTurns = interview.voice_turns?.[q.id] || [];
      if (!existingTurns.length) voiceSession.speakAssistantMessage(q.text);
    }
    updateDevices();
    if (focusQuestion && workspaceVisible()) byId("miQuestionText").focus();
  }

  function reportAction(sid, qid, suffix, pending, method, data) {
    return perform(pending, async () => {
      interview = await request(`/${sid}/answers/${qid}${suffix}`, method, data);
      if (suffix === "/retry") {
        acceptInterview(interview);
      } else {
        renderReport();
        byId(`miReview-${qid}`)?.focus({ preventScroll: true });
      }
    });
  }

  function appendRewrite(panel, question, answer) {
    const sid = interview.id;
    if (answer.rewrite) {
      const box = el("details");
      box.append(el("summary", "改写后的回答"), el("p", answer.rewrite, "mi-pre"));
      panel.append(box);
    }
    const actions = el("div", undefined, "mi-actions");
    if (answer.text) {
      actions.append(button(answer.rewrite ? "重新改写" : "AI 改写", () =>
        reportAction(sid, question.id, "/rewrite", "正在改写回答…", "POST")));
    }
    actions.append(button("重练本题", () => reportAction(sid, question.id, "/retry", "正在创建重练…", "POST")));
    panel.append(actions);
  }

  function statusBadge(label, status) {
    const node = el("span", label, "mi-status-badge");
    node.dataset.status = status || "unknown";
    return node;
  }

  function appendEvaluation(panel, result, media) {
    if (!result) {
      panel.append(el("p", "尚无评分，补全或校正作答文本后可重新评分。", "mi-muted"));
      return;
    }
    const grid = el("dl", undefined, "mi-score-grid");
    for (const [key, label] of Object.entries(dimensions)) {
      const item = el("div");
      item.append(el("dt", label), el("dd", result.scores[key]));
      grid.append(item);
    }
    panel.append(grid, el("p", result.summary));
    if (Array.isArray(result.findings) && result.findings.length) {
      const findingsBox = el("div", undefined, "mi-findings");
      for (const finding of result.findings) {
        const row = el("div", undefined, "mi-finding-row");
        const head = el("div", undefined, "mi-finding-head");
        head.append(
          statusBadge(CAPABILITY_LABELS[finding.capability_status] || finding.capability_status, finding.capability_status),
          el("strong", finding.requirement || "岗位要求"),
        );
        row.append(head);
        if (finding.reason) row.append(el("p", finding.reason));
        if (finding.recommended_action) row.append(el("p", finding.recommended_action, "mi-muted"));
        findingsBox.append(row);
      }
      panel.append(findingsBox);
    }
    if (Array.isArray(result.uncertainties) && result.uncertainties.length) {
      const uList = el("ul", undefined, "mi-uncertainties");
      uList.append(...result.uncertainties.map((text) => el("li", text)));
      panel.append(el("h4", "待确认疑点"), uList);
    }
    if (result.evidence.length) {
      const evidence = el("ul");
      for (const entry of result.evidence) {
        const item = el("li");
        if (media && entry.at !== null) {
          item.append(button(`跳到 ${entry.at} 秒`, () => {
            media.currentTime = entry.at;
            media.play().catch(() => {});
          }, "mi-link"), " ");
        }
        item.append(`“${entry.quote}”${entry.note ? " · " + entry.note : ""}`);
        evidence.append(item);
      }
      panel.append(el("h4", "原文依据"), evidence);
    }
    if (result.quote_verifiable === false && Array.isArray(result.unverifiable_quotes) && result.unverifiable_quotes.length) {
      const warn = el("div", undefined, "mi-unverifiable");
      warn.append(el("strong", "不可验证引文（未保存为事实）"));
      const uqList = el("ul");
      uqList.append(...result.unverifiable_quotes.map((entry) => el("li", `“${entry.quote}”`)));
      warn.append(uqList);
      panel.append(warn);
    }
    if (result.suggestions.length) {
      const list = el("ul");
      list.append(...result.suggestions.map((text) => el("li", text)));
      panel.append(el("h4", "改进建议"), list);
    }
    if (result.sample) {
      const sample = el("details");
      sample.append(el("summary", "示范回答"), el("p", result.sample, "mi-pre"));
      if (window.speechSynthesis) sample.append(button("朗读示范", () => speak(result.sample), "mi-link"));
      panel.append(sample);
    }
  }

  function appendResumeProposal(details, task) {
    const editor = "/api/resume-editor";
    const proposal = el("div", undefined, "mi-growth");
    const open = button("用这项证据更新简历", () => perform("正在读取简历草稿…", async () => {
      const { drafts } = await request("/drafts", "GET", undefined, editor);
      proposal.replaceChildren();
      if (!drafts.length) {
        const link = el("a", "先在简历工坊创建草稿", "mi-link");
        link.href = "/user-center/resumes";
        proposal.append(link);
        return;
      }
      const label = el("label", "选择简历");
      const select = el("select");
      for (const draft of drafts) {
        const option = el("option", draft.title);
        option.value = draft.id;
        select.append(option);
      }
      label.append(select);
      const diff = el("div");
      select.onchange = () => diff.replaceChildren();
      const preview = button("预览修改", () => perform("正在准备简历修改预览…", async () => {
        const payload = { draft_id: select.value, source_id: task.id };
        diff.replaceChildren();
        const data = await request("/propose-from-evidence", "POST", payload, editor);
        const change = data.changes[0];
        if (select.value !== payload.draft_id) return;
        if (!change.added_lines.length) {
          diff.append(el("p", "这份简历已包含该证据。"));
          return;
        }
        diff.append(el("h4", change.section));
        const before = el("details");
        before.append(el("summary", "查看原文"), el("p", change.before || "原简历没有这一节。", "mi-pre"));
        diff.append(before);
        for (const line of change.added_lines) diff.append(el("p", "+ " + line.replace(/^- /, ""), "mi-pre"));
        diff.append(button("确认保存新版本", () => perform("正在保存简历新版本…", async () => {
          const saved = await request("/propose-from-evidence", "POST", {
            ...payload, revision: data.revision, evidence_id: data.evidence_source.evidence_id,
          }, editor);
          diff.replaceChildren(el("p", `已保存为第 ${saved.revision} 版。`));
        }), "mi-button mi-primary"));
      }));
      proposal.append(label, preview, diff);
    }));
    details.append(open, proposal);
  }

  function appendGrowth(panel, question, answer) {
    const task = interview.growth_tasks?.[question.id];
    const evalCap = answer.evaluation?.capability_status || "evidence_missing";
    const evalReq = answer.evaluation?.requirement || question.category || "";
    const details = el("details");
    details.open = Boolean(task);
    details.className = "mi-growth";
    details.append(el("summary", task ? "成长任务与成果核验" : "加入成长计划"));
    if (task) {
      const statusRow = el("div", undefined, "mi-finding-head");
      statusRow.append(
        statusBadge(CAPABILITY_LABELS[task.capability_status] || task.capability_status || "待补原始证据", task.capability_status),
        statusBadge(EVIDENCE_LABELS[task.evidence_status] || task.evidence_status || "未提交成果", task.evidence_status),
      );
      if (task.evidence_written_back) statusRow.append(statusBadge("已写回职业证据", "artifact_verified"));
      details.append(statusRow);
      if (task.verification_feedback) {
        details.append(el("p", task.verification_feedback, task.evidence_status === "returned_for_revision" ? "mi-feedback-warn" : "mi-muted"));
      }
    }
    const fields = {};
    const defaultTitle = task?.title || (
      evalCap === "confirmed_gap"
        ? (answer.evaluation?.suggestions?.[0] || `定向练习并重答：${question.text}`)
        : `补充原始证据并重答：${question.text}`
    );
    const values = {
      title: ["任务", defaultTitle],
      requirement: ["对应岗位要求", task?.requirement || evalReq],
      deliverable: ["交付物", task?.deliverable || (evalCap === "confirmed_gap" ? "小规模练习代码/运行日志与复练回答" : "已有项目代码/文档证据与复练回答")],
      acceptance_criteria: ["验收标准", task?.acceptance_criteria || "对照题目说明真实操作、依据和结果，记录未解决的问题"],
      hours: ["预计小时", task?.hours || 1],
      weekly_hours: ["每周预算（小时）", interview.weekly_hours || 4],
      artifact_ref: ["成果链接或路径", task?.artifact_ref || ""],
      evidence: ["成果说明", task?.artifact_text || task?.evidence || ""],
    };
    for (const [key, [label, value]] of Object.entries(values)) {
      const wrapper = el("label", label);
      const numeric = key === "hours" || key === "weekly_hours";
      const singleLine = numeric || key === "requirement" || key === "artifact_ref";
      const input = el(singleLine ? "input" : "textarea");
      input.value = value;
      if (numeric) { input.type = "number"; input.min = "0.25"; input.max = "168"; input.step = "0.25"; }
      else if (singleLine) { input.type = "text"; input.maxLength = key === "artifact_ref" ? 1000 : 200; }
      else { input.rows = key === "evidence" ? 3 : 2; input.maxLength = key === "evidence" ? 4000 : key === "title" ? 200 : 1000; }
      wrapper.append(input);
      details.append(wrapper);
      fields[key] = input;
    }
    if (task) {
      details.append(el("p", `${task.phase || ""} · ${task.schedule_reason || ""}`.replace(/^ · | · $/g, ""), "mi-muted"));
      const link = el("a", "在成长规划中查看", "mi-link");
      link.href = "/user-center#plan-workspace";
      details.append(link);
    }
    const actions = el("div", undefined, "mi-actions");
    actions.append(button("保存任务", () => perform("正在保存成长任务…", async () => {
      const payload = Object.fromEntries(Object.entries(fields).map(([key, input]) => [key, input.value]));
      payload.capability_status = task?.capability_status || evalCap;
      acceptInterview(await request(`/${interview.id}/answers/${question.id}/growth`, "POST", payload));
    }), "mi-button mi-primary"));
    if (task) {
      actions.append(button("核对后确认成果", () => perform("正在保存验收结果…", async () => {
        acceptInterview(await request(`/${interview.id}/answers/${question.id}/growth/verify`, "POST", {
          action: "verify",
          artifact_text: fields.evidence.value,
          artifact_ref: fields.artifact_ref.value,
        }));
      })));
      actions.append(button("退回补充", () => perform("正在退回补充…", async () => {
        acceptInterview(await request(`/${interview.id}/answers/${question.id}/growth/verify`, "POST", {
          action: "return",
          feedback: "请对照验收标准补充可核对的交付物细节。",
        }));
      }), "mi-link mi-danger"));
      if (task.evidence_status === "artifact_verified" && !task.evidence_written_back) {
        actions.append(button("写回职业证据", () => perform("正在写回职业证据…", async () => {
          acceptInterview(await request(`/${interview.id}/answers/${question.id}/growth/verify`, "POST", {
            action: "write_back",
            write_back: true,
          }));
        }), "mi-button mi-primary"));
      }
      if (task.evidence || task.artifact_ref) {
        actions.append(button("复练原题", () => reportAction(interview.id, question.id, "/retry", "正在准备复练…", "POST")));
      }
    }
    details.append(actions);
    if (task?.evidence_status === "artifact_verified" && task.evidence_written_back) appendResumeProposal(details, task);
    panel.append(details);
  }

  function reviewCard(question, answer, number) {
    const card = el("article", undefined, "mi-card mi-review");
    card.id = `miReview-${question.id}`;
    card.tabIndex = -1;
    card.toggleAttribute("data-followup", Boolean(question.parent));
    const top = el("div", undefined, "mi-review-top");
    top.append(el("h3", `${question.parent ? "追问" : `第 ${number} 题`} · ${question.text}`));
    top.append(el("strong", answer.evaluation ? `${answer.evaluation.score} 分` : "待评分", "mi-score"));
    card.append(top);
    const grid = el("div", undefined, "mi-review-grid");
    const recording = el("div");
    const sid = interview.id;
    const media = answer.media ? player(answer.media_type, answer.media) : null;
    if (media) {
      recording.append(media, button("删除录制", () => {
        if (window.confirm("删除这道题的录制？作答文本和评分会保留。")) {
          reportAction(sid, question.id, "/media", "正在删除录制…", "DELETE");
        }
      }, "mi-link mi-danger"));
    }
    if (answer.seconds) {
      const metrics = [`录制 ${answer.seconds} 秒`];
      const length = (answer.text.match(/[\p{L}\p{N}]/gu) || []).length;
      if (answer.seconds >= 10 && length) metrics.push(`按转写估算 ${Math.round(length * 60 / answer.seconds)} 字/分钟`);
      if (answer.delivery?.pauses) metrics.push(`音量估算静音 ${answer.delivery.pauses} 次，共 ${answer.delivery.seconds} 秒`);
      const fillers = (answer.text.match(/嗯+|呃+|额+(?=[，、。！？\s]|$)/g) || []).length;
      if (fillers) metrics.push(`转写含 ${fillers} 处语气词`);
      recording.append(el("p", metrics.join(" · "), "mi-muted"));
    }
    recording.append(el("h4", "作答文本"), el("p", answer.text || "尚无转写", "mi-pre"));
    const revise = el("details");
    const input = el("textarea");
    input.rows = 4;
    input.maxLength = 5000;
    input.value = answer.text;
    input.setAttribute("aria-label", "校正作答文本");
    const controls = el("div", undefined, "mi-actions");
    if (media && serverAsr) controls.append(button("从录制转写", () =>
      perform("正在转写录制…", async () => {
        const result = await request(`/${sid}/answers/${question.id}/transcribe`, "POST");
        input.value = result.text;
        input.focus();
      })));
    controls.append(button("保存并重新评分", () =>
      reportAction(sid, question.id, "", "正在重新评分…", "PATCH", { text: input.value })));
    revise.append(el("summary", "校正作答文本"), input, controls);
    recording.append(revise);
    if (answer.revisions.length) {
      const previous = el("details");
      previous.append(el("summary", "校正历史"));
      for (const revision of answer.revisions) {
        previous.append(el("p", revision.evaluation ? `${revision.evaluation.score} 分` : "待评分", "mi-muted"));
        previous.append(el("p", revision.text || "无转写", "mi-pre"));
      }
      recording.append(previous);
    }
    const feedback = el("div");
    feedback.append(el("h4", "题目反馈"));
    appendEvaluation(feedback, answer.evaluation, media);
    appendRewrite(feedback, question, answer);
    appendGrowth(feedback, question, answer);
    grid.append(recording, feedback);
    card.append(grid);
    return card;
  }

  function renderCaseMaterial(container) {
    const material = interview.setup.case;
    container.hidden = !material;
    container.replaceChildren();
    if (!material) return;
    container.append(el("h3", material.title), el("p", material.background, "mi-pre"));
    if (material.table?.length) {
      const scroll = el("div", undefined, "mi-case-scroll");
      scroll.tabIndex = 0;
      scroll.setAttribute("role", "region");
      scroll.setAttribute("aria-label", material.title);
      const table = el("table");
      const header = table.createTHead().insertRow();
      for (const title of material.table[0]) {
        const cell = el("th", title);
        cell.scope = "col";
        header.append(cell);
      }
      const body = table.createTBody();
      for (const row of material.table.slice(1)) {
        body.insertRow().append(...row.map((cell) => el("td", cell)));
      }
      scroll.append(table);
      container.append(scroll);
    }
    if (material.material) container.append(el("pre", material.material, "mi-case-text"));
  }

  function renderReport() {
    const head = el("section", undefined, "mi-card mi-report-head");
    const role = el("div");
    role.append(el("h2", [interview.company, interview.role].filter(Boolean).join(" · ")));
    const graded = Object.values(interview.answers).filter((answer) => answer.evaluation).length;
    role.append(el("p", `${goalLabels[interview.goal] || interview.setup.type} · 已答 ${interview.answered} / ${interview.total} · 已评分 ${graded} 题`, "mi-muted"));
    head.append(role, el("strong", interview.score === null ? "待评分" : `${interview.score} 分`, "mi-score"));
    const cards = el("div", undefined, "mi-report-answers");
    if (interview.setup.case) {
      const material = el("section", undefined, "mi-card mi-review mi-case-material");
      renderCaseMaterial(material);
      cards.append(material);
    }
    if (interview.retry_of) {
      const previous = interview.retry_of;
      const diff = interview.before_after_diff || Object.values(interview.answers)[0]?.evaluation?.before_after_diff;
      const comparison = el("section", undefined, "mi-card mi-review");
      comparison.append(el("h3", "复练前后证据对比"));
      const before = previous.score === null || previous.score === undefined ? "待评分" : `${previous.score} 分`;
      const prevStatus = CAPABILITY_LABELS[diff?.previous_capability_status || previous.capability_status] || "暂无法判断";
      const currStatus = CAPABILITY_LABELS[diff?.current_capability_status] || "待评分";
      const metaRow = el("div", undefined, "mi-finding-head");
      metaRow.append(
        statusBadge(`前：${prevStatus}`, diff?.previous_capability_status || previous.capability_status),
        el("span", "→", "mi-muted"),
        statusBadge(`后：${currStatus}`, diff?.current_capability_status),
        el("span", `${before} → ${interview.score === null ? "待评分" : interview.score + " 分"}`, "mi-muted"),
      );
      comparison.append(metaRow);
      if (diff?.added_evidence?.length) {
        const added = el("ul");
        added.append(...diff.added_evidence.map((quote) => el("li", `“${quote}”`)));
        comparison.append(el("h4", "新增原文依据"), added);
      }
      if (diff?.remaining_uncertainties?.length) {
        const rem = el("ul", undefined, "mi-uncertainties");
        rem.append(...diff.remaining_uncertainties.map((item) => el("li", item)));
        comparison.append(el("h4", "仍存在的疑点"), rem);
      }
      const details = el("details");
      details.append(el("summary", "查看上次作答与关联成果"), el("p", previous.text || "无转写", "mi-pre"));
      if (previous.practice_evidence) {
        const evLabel = EVIDENCE_LABELS[previous.evidence_status] || "本人自述";
        details.append(el("h4", `复练前成果（${evLabel}）`), el("p", previous.practice_evidence, "mi-pre"));
      }
      comparison.append(details);
      cards.append(comparison);
    }
    let number = 0;
    for (const question of interview.questions) {
      if (!question.parent) number += 1;
      const answer = interview.answers[question.id];
      if (answer) cards.append(reviewCard(question, answer, number));
    }
    views.report.replaceChildren(head, cards);
  }

  function acceptInterview(state, focusQuestion = false) {
    interview = state;
    if (state.completed) {
      exitRoom();
      renderReport();
      show("report");
    } else {
      clearDraft();
      renderRoom(focusQuestion);
    }
  }

  function practiceName(item) {
    const title = [item.company, item.role].filter(Boolean).join(" · ");
    const label = item.retry_of ? "专项重练" : goalLabels[item.goal];
    return label && label !== item.role ? `${title} · ${label}` : title;
  }

  function retryQuestion(item) {
    return perform("正在创建重练…", () => openRetry(item));
  }

  async function openRetry(item) {
    acceptInterview(await request(`/${item.session}/answers/${item.question}/retry`, "POST"));
  }

  function renderStudioGrowth(sessions) {
    const scores = sessions.filter((item) => item.completed && Number.isFinite(item.score))
      .slice(0, 7).map((item) => item.score).reverse();
    const chart = byId("miGrowthChart");
    const result = byId("miGrowthResult");
    chart.toggleAttribute("hidden", !scores.length);
    result.hidden = !scores.length;
    byId("miGrowthEmpty").hidden = Boolean(scores.length);
    if (!scores.length) return;

    const points = scores.map((score, index) => [scores.length === 1 ? 132 : 4 + 256 * index / (scores.length - 1),
      63 - score * .56]);
    const latest = scores.at(-1);
    const [x, y] = points.at(-1);
    const line = points.map((point) => point.join(","));
    const delta = byId("miGrowthDelta");
    chart.setAttribute("aria-label", `近 ${scores.length} 次已评分练习，从早到晚 ${scores.join("、")} 分`);
    byId("miGrowthLine").setAttribute("points", line.join(" "));
    byId("miGrowthArea").setAttribute("d", points.length > 1 ? `M ${line.join(" L ")} L ${x},70 L 4,70 Z` : "");
    byId("miGrowthPoint").setAttribute("cx", x);
    byId("miGrowthPoint").setAttribute("cy", y);
    byId("miGrowthScore").textContent = latest;
    delta.hidden = scores.length < 2;
    if (!delta.hidden) {
      const change = latest - scores.at(-2);
      delta.textContent = change === 0 ? "与上次持平" : `较上次 ${change > 0 ? "+" : ""}${change}`;
      delta.toggleAttribute("data-positive", change > 0);
    }
  }

  function renderStudioPlan(tasks) {
    const list = byId("miPlanTasks");
    list.hidden = !tasks.length;
    byId("miPlanEmpty").hidden = Boolean(tasks.length);
    list.replaceChildren(...tasks.map((task) => {
      const row = el("li");
      const action = button("", () => openSession(task.session, task.question), "mi-plan-task");
      action.toggleAttribute("data-done", task.done);
      const mark = el("span", task.done ? "✓" : "", "mi-task-mark");
      const arrow = el("span", "›");
      mark.setAttribute("aria-label", task.done ? "已完成" : "进行中");
      arrow.setAttribute("aria-hidden", "true");
      action.append(mark, el("span", task.title, "mi-task-name"), arrow);
      row.append(action);
      return row;
    }));
  }

  function updateStudio(history) {
    const data = history.studio || {};
    const role = setupForm.elements.role;
    if (!setupForm.hidden && !role.disabled && role.value === (studio.role || "")) {
      role.value = data?.role || "";
    }
    studio = data;
    renderStudioGrowth(history.sessions);
    renderStudioPlan(studio.tasks || []);
    byId("miPlanAction").hidden = false;
    byId("miPlanActionTitle").textContent = studio.latest ? "制定面试提升计划" : "开始第一次练习";
    byId("miPlanActionInfo").textContent = studio.latest ? "从复盘里选一道题，添加提升任务。" : "练习结束后，从复盘中制定提升计划。";
    byId("miStudioRetry").hidden = !history.mistakes.length;
    const item = studio.active || studio.latest;
    const card = byId("miContinue");
    card.hidden = !item;
    if (item) {
      const retry = !studio.active && studio.retry;
      const date = new Date(item.created * 1000).toLocaleDateString("zh-CN", { month: "long", day: "numeric" });
      const action = studio.active ? "继续练习" : retry ? "专项重练" : "查看复盘";
      byId("miContinueTitle").textContent = studio.active ? "继续上次的练习" : "上一次练习";
      byId("miContinueName").textContent = practiceName(item);
      byId("miContinueInfo").textContent = retry ? `${date} · 待重练：${retry.text}` : date;
      byId("miContinueAction").setAttribute("aria-label", `${action} · ${practiceName(item)}`);
      byId("miContinueProgress").hidden = !studio.active || !item.total;
      if (studio.active && item.total) {
        byId("miContinueProgressLabel").textContent = `已答 ${item.answered} / ${item.total}`;
        const progress = byId("miContinueBar");
        progress.max = item.total;
        progress.value = item.answered;
      }
    }
    if (!setupForm.hidden) updateSetupContext();
  }

  async function refreshStudio() {
    const version = ++studioRequest;
    try {
      const history = await request();
      if (version === studioRequest) updateStudio(history);
    } catch {
      // History can be loaded explicitly after the workspace finishes signing in.
    }
  }

  async function loadHistory(data) {
    const version = ++studioRequest;
    const history = data || await request();
    if (version === studioRequest) updateStudio(history);
    const sessions = byId("miHistoryList");
    const mistakes = byId("miMistakes");
    sessions.replaceChildren();
    mistakes.replaceChildren();
    if (!history.sessions.length) sessions.append(el("li", "还没有面试记录。", "mi-muted"));
    if (!history.mistakes.length) mistakes.append(el("li", "暂无待重练题目。", "mi-muted"));
    for (const item of history.sessions) {
      const row = el("li");
      const info = el("div");
      info.append(el("strong", practiceName(item)));
      const date = new Date(item.created * 1000).toLocaleString("zh-CN", { dateStyle: "medium", timeStyle: "short" });
      info.append(el("p", `${date} · ${item.completed ? "已完成" : "进行中"} · ${item.answered}/${item.total}${item.score === null ? "" : " · " + item.score + " 分"}`, "mi-muted"));
      const actions = el("div", undefined, "mi-actions");
      actions.append(button(item.completed ? "看复盘" : "继续", () => openSession(item.id)));
      actions.append(button("删除", () => {
        if (window.confirm("删除这场面试及其录制？")) {
          perform("正在删除面试…", async () => {
            await request(`/${item.id}`, "DELETE");
            await loadHistory();
          });
        }
      }, "mi-link mi-danger"));
      row.append(info, actions);
      sessions.append(row);
    }
    for (const item of history.mistakes) {
      const row = el("li");
      const info = el("div");
      info.append(el("strong", item.text), el("p", `${item.role} · 最高 ${item.score} 分`, "mi-muted"));
      row.append(info, button("重练", () => retryQuestion(item)));
      mistakes.append(row);
    }
  }

  function openSession(id, growthQuestion) {
    return perform("正在打开练习…", async () => {
      acceptInterview(await request(`/${encodeURIComponent(id)}`));
      if (growthQuestion !== undefined) {
        const review = growthQuestion ? byId(`miReview-${growthQuestion}`) :
          views.report.querySelector(".mi-review[id]");
        const details = review?.querySelector("details.mi-growth");
        if (details) details.open = true;
        review?.focus();
      }
    });
  }

  function navTo(name) {
    if (busy) return;
    if (!views.room.hidden && (recorder || draft || field.value.trim()) && !window.confirm("离开会丢弃未提交的回答，继续吗？")) return;
    exitRoom();
    notice("");
    show(name);
    if (name === "history") perform("正在读取练习记录…", loadHistory);
    if (name === "setup") refreshStudio();
  }

  function updateSetupContext() {
    const fields = setupForm.elements;
    const hasRole = selectedGoal === "mock" || selectedGoal === "case";
    fields.role.disabled = !hasRole;
    fields.role.required = hasRole;
    const source = byId("miResumeSource");
    source.hidden = !studio.has_resume;
    fields.use_resume.disabled = !studio.has_resume || selectedGoal === "case";
    fields.use_resume.parentElement.title = studio.resume_name || "";
    byId("miResumeOptions").hidden = selectedGoal !== "project" &&
      (selectedGoal === "case" || !studio.has_resume);
  }

  function selectGoal(goal, trigger) {
    selectedGoal = goal;
    setupForm.hidden = !goal;
    for (const node of goalButtons) {
      if (node.hasAttribute("aria-expanded")) node.setAttribute("aria-expanded", String(node.dataset.goal === goal));
    }
    if (!goal) {
      trigger?.focus();
      return;
    }
    const fields = setupForm.elements;
    const hasRole = goal === "mock" || goal === "case";
    byId("miTargetFields").hidden = !hasRole;
    byId("miCompanyField").hidden = goal !== "mock";
    fields.company.disabled = goal !== "mock";
    byId("miJdField").hidden = !hasRole;
    fields.jd.disabled = !hasRole;
    byId("miQuestionsField").hidden = goal === "case";
    fields.questions.disabled = goal === "case";
    fields.project.disabled = goal !== "project";
    fields.project.parentElement.hidden = fields.project.disabled;
    fields.count.value = goal === "mock" ? "5" : "3";
    setupForm.querySelector("details").open = false;
    updateSetupContext();
    if (hasRole && !fields.role.value) fields.role.value = studio.role || "";
    const heading = byId("miSetupTitle");
    heading.textContent = goalLabels[goal];
    heading.focus();
  }

  function startPractice(data) {
    return perform(data.goal === "quick" || data.questions?.length ? "正在创建练习…" : "AI 正在准备练习…", async () => {
      acceptInterview(await request("", "POST", data));
    });
  }

  async function quickPractice() {
    const previous = interview?.id;
    await startPractice({ goal: "quick", count: 3, difficulty: "入门", style: "温和引导" });
    const id = interview?.id;
    if (!id || id === previous || !byId("miVoiceToggle")) return;
    const permission = await navigator.permissions?.query({ name: "microphone" }).catch(() => null);
    if (permission?.state === "granted" && interview?.id === id && workspaceVisible() && !views.room.hidden) {
      byId("miVoiceToggle").click();
    }
  }

  for (const node of goalButtons) {
    node.addEventListener("click", () => {
      const goal = node.dataset.goal;
      if (goal === "quick") quickPractice();
      else selectGoal(goal === selectedGoal ? null : goal, node);
    });
  }
  byId("miCloseSetup").addEventListener("click", () => {
    selectGoal(null, goalButtons.find((node) => node.dataset.goal === selectedGoal));
  });
  byId("miQuickStart").addEventListener("click", quickPractice);
  byId("miGrowthHistory").addEventListener("click", () => navTo("history"));
  byId("miPlanAction").addEventListener("click", () => {
    if (studio.latest) openSession(studio.latest.id, studio.retry?.question ?? null);
    else quickPractice();
  });
  byId("miStudioRetry").addEventListener("click", () => {
    perform("正在查找可重练的题目…", async () => {
      const history = await request();
      if (history.studio?.retry) await openRetry(history.studio.retry);
      else {
        await loadHistory(history);
        show("history");
      }
    });
  });
  byId("miContinueAction").addEventListener("click", () => {
    if (studio.active) openSession(studio.active.id);
    else if (studio.retry) retryQuestion(studio.retry);
    else if (studio.latest) openSession(studio.latest.id);
  });
  setupForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const form = new FormData(setupForm);
    const data = Object.fromEntries(form.entries());
    data.goal = selectedGoal;
    data.count = Number(data.count);
    data.followups = form.has("followups");
    data.use_resume = form.has("use_resume");
    data.questions = (data.questions || "").split(/\r?\n/).map((text) => text.trim()).filter(Boolean);
    startPractice(data);
  });

  answerForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!interview?.current || recorder || busy) return;
    const text = field.value.trim();
    if (!text && !draft) {
      notice("请输入回答或录制一段作答。", true);
      field.focus();
      return;
    }
    const data = { text, seconds, segments, delivery, transcribe: asr.checked };
    let body = data;
    if (draft) {
      body = new FormData();
      body.append("answer", JSON.stringify(data));
      body.append("recording", draft, draft.type.includes("mp4") ? "answer.mp4" : "answer.webm");
    }
    const next = continuous;
    perform("正在保存回答并评估是否追问…", async () => {
      const state = await request(`/${interview.id}/answers/${interview.current}`, "POST", body);
      endRecognition();
      if (!next) releaseStream();
      acceptInterview(state, true);
    }).then(async () => {
      if (!next || !continuous || draft || field.value.trim() || views.room.hidden) return;
      const id = interview.current;
      await speak(byId("miQuestionText").textContent);
      if (continuous && id === interview.current && !views.room.hidden) {
        startRecording().catch((error) => deviceStatus(error.message));
      }
    });
  });

  voiceToggle?.addEventListener("click", () => {
    if (voiceSession?.active) stopVoiceDialogue();
    else void startVoiceDialogue();
  });
  voiceOrb?.addEventListener("click", () => {
    if (!voiceSession?.active) {
      void startVoiceDialogue();
    } else if (voiceSession.state === "speaking" || voiceSession.state === "thinking") {
      voiceSession.triggerBargeIn("manual");
    } else {
      voiceSession.commitNow();
    }
  });
  voiceTurnAction?.addEventListener("click", () => {
    voiceSession?.commitNow();
  });
  voiceMute?.addEventListener("click", () => {
    if (!voiceSession?.active) return;
    voiceSession.setMuted(!voiceSession.muted);
    setVoiceVisualState(voiceSession.state);
  });
  noiseToggle?.addEventListener("click", () => {
    voiceNoiseFilter = !voiceNoiseFilter;
    noiseToggle.setAttribute("aria-pressed", String(voiceNoiseFilter));
    noiseToggle.textContent = voiceNoiseFilter ? "降噪已开" : "降噪已关";
    voiceSession?.setNoiseFilter(voiceNoiseFilter);
  });
  for (const modeBtn of modeButtons) {
    modeBtn.addEventListener("click", () => {
      voiceMode = modeBtn.dataset.voiceMode || "thoughtful";
      for (const btn of modeButtons) {
        btn.setAttribute("aria-pressed", String(btn === modeBtn));
      }
      voiceSession?.setMode(voiceMode);
    });
  }
  byId("miCheck").addEventListener("click", () => perform("正在检测录制设备…", checkDevices));
  camera.addEventListener("change", () => { releaseStream(); deviceStatus(""); });
  recordButton.addEventListener("click", () => {
    if (recorder) stopRecording();
    else if (interview.setup.mode === "连续面试" && !continuous) beginContinuous();
    else perform("正在开启录制…", startRecording);
  });
  byId("miPause").addEventListener("click", () => {
    if (recorder?.state === "recording") {
      seconds = elapsed();
      activeSince = 0;
      if (meter) meter.quietAt = null;
      recorder.pause();
      endRecognition();
    } else if (recorder?.state === "paused") {
      recorder.resume();
      activeSince = performance.now();
      beginRecognition();
    }
    tick();
    updateDevices();
  });
  byId("miDiscard").addEventListener("click", () => {
    endRecognition();
    clearDraft();
    updateDevices();
  });
  byId("miSpeak").addEventListener("click", () => speak(byId("miQuestionText").textContent));
  byId("miFinish").addEventListener("click", () => {
    if ((draft || field.value.trim()) && !window.confirm("结束将丢弃当前未提交的回答，继续吗？")) return;
    stopVoiceDialogue();
    perform("正在生成复盘…", async () => acceptInterview(await request(`/${interview.id}/finish`, "POST")));
  });
  for (const tab of tabs) tab.addEventListener("click", () => navTo(tab.dataset.view));
  document.addEventListener("workspace:section-change", () => {
    if (workspaceVisible()) {
      if (pendingSession) {
        const id = pendingSession;
        pendingSession = null;
        openSession(id);
      } else if (!views.setup.hidden) {
        refreshStudio();
      }
      return;
    }
    continuous = false;
    stopVoiceDialogue();
    endSpeech();
    stopRecording();
    releaseStream();
    app.querySelectorAll("audio[controls], video[controls]").forEach((media) => media.pause());
    deviceStatus("");
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && voiceSession?.active) stopVoiceDialogue();
  });
  if (workspaceVisible() && !pendingSession) refreshStudio();
  window.addEventListener("pagehide", exitRoom);
  if (!Recognition && !serverAsr) {
    asr.disabled = true;
    asr.parentElement.title = "此浏览器不支持语音转写，可手动填写转写。";
  }
})();
