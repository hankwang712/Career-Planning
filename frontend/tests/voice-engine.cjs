const assert = require("node:assert/strict");
const voice = require("../static/voice-engine.js");

// 1. Noise filtering: reject ambient fan rumble, keyboard clicks, and low-level noise.
{
  const fanRumble = voice.evaluateVoiceFrame({
    rms: 0.04,
    zcr: 0.008,
    voiceBandRatio: 0.18,
    noiseFloor: 0.008,
    bargeInGuard: false,
    noiseFilterEnabled: true,
  });
  assert.equal(fanRumble.isSpeech, false);
  assert.equal(fanRumble.isFilteredNoise, true);

  const keyboardClick = voice.evaluateVoiceFrame({
    rms: 0.055,
    zcr: 0.42,
    voiceBandRatio: 0.24,
    noiseFloor: 0.008,
    bargeInGuard: false,
    noiseFilterEnabled: true,
  });
  assert.equal(keyboardClick.isSpeech, false);
  assert.equal(keyboardClick.isFilteredNoise, true);

  const humanSpeech = voice.evaluateVoiceFrame({
    rms: 0.042,
    zcr: 0.09,
    voiceBandRatio: 0.74,
    noiseFloor: 0.008,
    bargeInGuard: false,
    noiseFilterEnabled: true,
  });
  assert.equal(humanSpeech.isSpeech, true);
  assert.equal(humanSpeech.isFilteredNoise, false);

  // Barge-in guard enforces a higher SNR bar while AI is speaking to prevent speaker bleed.
  const mildBleed = voice.evaluateVoiceFrame({
    rms: 0.018,
    zcr: 0.08,
    voiceBandRatio: 0.65,
    noiseFloor: 0.008,
    bargeInGuard: true,
    noiseFilterEnabled: true,
  });
  assert.equal(mildBleed.isSpeech, false);

  const clearInterruption = voice.evaluateVoiceFrame({
    rms: 0.055,
    zcr: 0.1,
    voiceBandRatio: 0.78,
    noiseFloor: 0.008,
    bargeInGuard: true,
    noiseFilterEnabled: true,
  });
  assert.equal(clearInterruption.isSpeech, true);
}

// 2. Markdown cleanup & streaming sentence splitter for low-latency TTS.
{
  const cleaned = voice.stripMarkdownForSpeech("## 建议\n- **核心结论**：查看 `README.md` 和 [文档](https://example.com)");
  assert.equal(cleaned.includes("**"), false);
  assert.equal(cleaned.includes("##"), false);
  assert.equal(cleaned.includes("https://"), false);
  assert.equal(cleaned.includes("核心结论"), true);

  const first = voice.extractCompleteSentences("你刚才提到用 Redis 做了缓存。那么在缓存击穿时", false);
  assert.deepEqual(first.sentences, ["你刚才提到用 Redis 做了缓存。"]);
  assert.equal(first.rest, "那么在缓存击穿时");

  const tail = voice.extractCompleteSentences(first.rest + "怎么处理？", true);
  assert.deepEqual(tail.sentences, ["那么在缓存击穿时怎么处理？"]);
  assert.equal(tail.rest, "");
}

// 3. Barge-in state machine: interrupts AI mid-sentence and forwards interrupted context on commit.
{
  const events = [];
  let utterancePayload = null;
  const session = new voice.CareerVoiceSession({
    mode: "thoughtful",
    onStateChange: (s) => events.push(s),
    onBargeIn: (info) => events.push({ bargeIn: info }),
    onUserUtterance: (u) => { utterancePayload = u; },
  });
  session.active = true;
  session.state = "speaking";
  session.speechQueue.spokenParts = ["我认为这个方案在并发量高时"];
  session.speechQueue.currentSentence = "可能会出现锁竞争。";

  const spoken = session.triggerBargeIn("voice");
  assert.equal(spoken, "我认为这个方案在并发量高时 可能会出现锁竞争。");
  assert.equal(session.state, "user_speaking");

  session.finalTranscript = "我其实用了分段锁加本地缓存，所以并没有全局锁竞争";
  const committed = session.commitNow();
  assert.equal(committed, true);
  assert.ok(utterancePayload);
  assert.equal(utterancePayload.interrupted, true);
  assert.equal(utterancePayload.interruptedAssistantText, "我认为这个方案在并发量高时 可能会出现锁竞争。");
  assert.equal(utterancePayload.text, "我其实用了分段锁加本地缓存，所以并没有全局锁竞争");
  session.stop();
}

console.log("Voice engine unit checks passed");
