const API_BASE = "http://localhost:8000";

let mediaRecorder = null;
let recordedChunks = [];
let recordingStream = null;
let recordingDetails = null;

chrome.runtime.onMessage.addListener((message) => {
  if (message.type === "START_RECORDING") {
    beginRecording(message).catch((error) => notifyFailure(error));
  }

  if (message.type === "STOP_RECORDING" && mediaRecorder) {
    mediaRecorder.stop();
  }
});

async function beginRecording({ streamId, token, title }) {
  if (mediaRecorder && mediaRecorder.state !== "inactive") {
    throw new Error("A recording is already in progress");
  }

  recordingDetails = { token, title };
  recordedChunks = [];
  recordingStream = await navigator.mediaDevices.getUserMedia({
    audio: {
      mandatory: {
        chromeMediaSource: "tab",
        chromeMediaSourceId: streamId,
      },
    },
    video: false,
  });

  const audioContext = new AudioContext();
  const source = audioContext.createMediaStreamSource(recordingStream);
  source.connect(audioContext.destination);

  mediaRecorder = new MediaRecorder(recordingStream, { mimeType: "audio/webm" });
  mediaRecorder.ondataavailable = (event) => {
    if (event.data.size > 0) recordedChunks.push(event.data);
  };
  mediaRecorder.onstop = () => finishRecording(audioContext);
  mediaRecorder.start(1000);
}

async function finishRecording(audioContext) {
  const details = recordingDetails;
  const blob = new Blob(recordedChunks, { type: "audio/webm" });
  mediaRecorder = null;
  recordingDetails = null;
  if (recordingStream) recordingStream.getTracks().forEach((track) => track.stop());
  recordingStream = null;
  await audioContext.close();

  try {
    const authHeaders = { Authorization: `Bearer ${details.token}` };
    const createResponse = await fetch(`${API_BASE}/meetings`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders },
      body: JSON.stringify({ title: details.title, platform: "browser" }),
    });
    if (!createResponse.ok) throw new Error("Could not create meeting session");

    const meeting = await createResponse.json();
    const formData = new FormData();
    formData.append("file", blob, `meeting_${meeting.id}.webm`);
    const uploadResponse = await fetch(`${API_BASE}/meetings/${meeting.id}/upload-audio`, {
      method: "POST",
      headers: authHeaders,
      body: formData,
    });
    if (!uploadResponse.ok) throw new Error("Audio upload failed");

    const processResponse = await fetch(`${API_BASE}/meetings/${meeting.id}/process`, {
      method: "POST",
      headers: authHeaders,
    });
    if (!processResponse.ok) throw new Error("Could not start meeting processing");

    await chrome.runtime.sendMessage({ type: "RECORDING_FINISHED", meetingId: meeting.id });
  } catch (error) {
    notifyFailure(error);
  }
}

function notifyFailure(error) {
  chrome.runtime.sendMessage({
    type: "RECORDING_FAILED",
    error: error instanceof Error ? error.message : "Recording failed",
  });
}
