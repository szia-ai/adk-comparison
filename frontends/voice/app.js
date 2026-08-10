// Riley voice console: mic -> PCM16 @16kHz -> WS binary; WS binary -> playback.
// Control JSON: turn_start / turn_end / interrupt / transcript / error.

const SOLUTIONS = {
  "pydantic-ai": 8201, "langgraph": 8202, "strands": 8203, "openai-agents": 8204,
  "google-adk": 8205, "crewai": 8206, "agent-framework": 8207, "haystack": 8208,
  "n8n": 8209, "dify": 8210, "langflow": 8211, "falcon": 8212,
};
const SAMPLE_RATE = 16000;

const el = {
  solution: document.getElementById("solution"),
  connect: document.getElementById("connect"),
  interrupt: document.getElementById("interrupt"),
  status: document.getElementById("status"),
  transcript: document.getElementById("transcript"),
};

for (const [slug, port] of Object.entries(SOLUTIONS)) {
  const option = document.createElement("option");
  option.value = port;
  option.textContent = `${slug} (ws://localhost:${port}/voice)`;
  if (slug === "openai-agents") option.selected = true;
  el.solution.appendChild(option);
}

let ws = null;
let audioContext = null;
let workletNode = null;
let mediaStream = null;
let playhead = 0;
let scheduledSources = [];

function setStatus(text, cls) {
  el.status.textContent = text;
  el.status.className = cls || "";
}

function addLine(role, text) {
  const line = document.createElement("div");
  line.className = role;
  line.textContent = `${role === "riley" ? "Riley" : "You"}: ${text}`;
  el.transcript.appendChild(line);
  el.transcript.scrollTop = el.transcript.scrollHeight;
}

function flushPlayback() {
  for (const source of scheduledSources) {
    try { source.stop(); } catch (_) { /* already done */ }
  }
  scheduledSources = [];
  playhead = audioContext ? audioContext.currentTime : 0;
}

function playPcm(arrayBuffer) {
  if (!audioContext) return;
  const pcm = new Int16Array(arrayBuffer);
  if (!pcm.length) return;
  const floats = new Float32Array(pcm.length);
  for (let i = 0; i < pcm.length; i++) floats[i] = pcm[i] / 0x8000;
  const buffer = audioContext.createBuffer(1, floats.length, SAMPLE_RATE);
  buffer.copyToChannel(floats, 0);
  const source = audioContext.createBufferSource();
  source.buffer = buffer;
  source.connect(audioContext.destination);
  const startAt = Math.max(playhead, audioContext.currentTime + 0.02);
  source.start(startAt);
  playhead = startAt + buffer.duration;
  scheduledSources.push(source);
  source.onended = () => {
    scheduledSources = scheduledSources.filter((s) => s !== source);
  };
}

async function connect() {
  const port = el.solution.value;
  ws = new WebSocket(`ws://localhost:${port}/voice`);
  ws.binaryType = "arraybuffer";

  ws.onopen = async () => {
    setStatus("live — talk!", "live");
    el.connect.textContent = "Disconnect";
    el.interrupt.disabled = false;

    audioContext = new (window.AudioContext || window.webkitAudioContext)();
    playhead = audioContext.currentTime;
    await audioContext.audioWorklet.addModule("pcm-worklet.js");
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
    });
    const source = audioContext.createMediaStreamSource(mediaStream);
    workletNode = new AudioWorkletNode(audioContext, "pcm-capture");
    workletNode.port.onmessage = (event) => {
      if (ws && ws.readyState === WebSocket.OPEN) ws.send(event.data);
    };
    source.connect(workletNode);
  };

  ws.onmessage = (event) => {
    if (event.data instanceof ArrayBuffer) {
      playPcm(event.data);
      return;
    }
    let message;
    try { message = JSON.parse(event.data); } catch (_) { return; }
    switch (message.type) {
      case "turn_start": setStatus("Riley speaking…", "speaking"); break;
      case "turn_end": setStatus("live — talk!", "live"); break;
      case "interrupt": flushPlayback(); setStatus("live — talk!", "live"); break;
      case "transcript":
        addLine(message.role === "assistant" ? "riley" : "debtor", message.text || "");
        break;
      case "error": setStatus(`error: ${message.message}`, ""); break;
      default: break; // additive protocol: ignore unknown types
    }
  };

  ws.onclose = () => disconnect(true);
  ws.onerror = () => setStatus("connection error", "");
}

function disconnect(fromClose) {
  if (ws && !fromClose) ws.close();
  ws = null;
  if (workletNode) { workletNode.disconnect(); workletNode = null; }
  if (mediaStream) { mediaStream.getTracks().forEach((t) => t.stop()); mediaStream = null; }
  if (audioContext) { audioContext.close(); audioContext = null; }
  flushPlayback();
  setStatus("disconnected", "");
  el.connect.textContent = "Connect";
  el.interrupt.disabled = true;
}

el.connect.addEventListener("click", () => (ws ? disconnect(false) : connect()));
el.interrupt.addEventListener("click", () => {
  flushPlayback();
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "interrupt" }));
  }
});
