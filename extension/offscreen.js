const API_BASE = "http://localhost:8000";
const PENDING_DB_NAME = "visionmeet-audio";
const PENDING_STORE_NAME = "recordings";
const PENDING_RECORDING_KEY = "pending";

let mediaRecorder = null;
let recordedChunks = [];
let recordingStream = null;
let microphoneStream = null;
let recordingMixStream = null;
let recordingDetails = null;
let audioContext = null;
let recorderFailure = null;

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.target !== "OFFSCREEN") return;

  if (message.type === "START_RECORDING") {
    beginRecording(message)
      .then(() => sendResponse({ ok: true }))
      .catch(async (error) => {
        await releaseRecordingResources();
        sendResponse({ ok: false, error: safeErrorMessage(error) });
      });
    return true;
  }

  if (message.type === "STOP_RECORDING") {
    if (!mediaRecorder || mediaRecorder.state !== "recording") {
      sendResponse({ ok: false, error: "No active recording" });
      return;
    }
    mediaRecorder.stop();
    sendResponse({ ok: true });
    return;
  }

  if (message.type === "RETRY_PENDING_RECORDING") {
    processPendingRecording(message.token)
      .then(() => sendResponse({ ok: true }))
      .catch((error) => sendResponse({ ok: false, error: safeErrorMessage(error) }));
    return true;
  }
});

async function beginRecording({ streamId, token, title, includeMicrophone }) {
  if (mediaRecorder && mediaRecorder.state !== "inactive") {
    throw new Error("A recording is already in progress");
  }

  const mimeType = ["audio/webm;codecs=opus", "audio/webm"].find((type) =>
    MediaRecorder.isTypeSupported(type)
  );
  if (!mimeType) throw new Error("This browser does not support WebM audio recording");

  recordingDetails = { token, title };
  recordedChunks = [];
  recorderFailure = null;
  recordingStream = await navigator.mediaDevices.getUserMedia({
    audio: {
      mandatory: {
        chromeMediaSource: "tab",
        chromeMediaSourceId: streamId,
      },
    },
    video: false,
  });
  if (includeMicrophone) {
    microphoneStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
      video: false,
    });
  }

  audioContext = new AudioContext();
  const output = audioContext.createMediaStreamDestination();
  const tabSource = audioContext.createMediaStreamSource(recordingStream);
  tabSource.connect(output);
  tabSource.connect(audioContext.destination);
  if (microphoneStream) {
    audioContext.createMediaStreamSource(microphoneStream).connect(output);
  }
  recordingMixStream = output.stream;
  await audioContext.resume();

  mediaRecorder = new MediaRecorder(recordingMixStream, { mimeType });
  mediaRecorder.ondataavailable = (event) => {
    if (event.data.size > 0) recordedChunks.push(event.data);
  };
  mediaRecorder.onerror = (event) => {
    recorderFailure = event.error || new Error("The audio recorder failed");
    if (mediaRecorder?.state === "recording") mediaRecorder.stop();
  };
  mediaRecorder.onstop = () => {
    finishRecording().catch((error) => notifyFailure(error, false));
  };
  const inputTracks = [
    ...recordingStream.getAudioTracks(),
    ...(microphoneStream?.getAudioTracks() || []),
  ];
  for (const track of inputTracks) {
    track.addEventListener(
      "ended",
      () => {
        if (mediaRecorder?.state === "recording") mediaRecorder.stop();
      },
      { once: true }
    );
  }
  mediaRecorder.start(1000);
}

async function finishRecording() {
  const details = recordingDetails;
  const mimeType = mediaRecorder?.mimeType || "audio/webm";
  const blob = new Blob(recordedChunks, { type: mimeType });
  await releaseRecordingResources();

  if (recorderFailure) {
    await notifyFailure(recorderFailure, false);
    return;
  }
  if (!details || blob.size === 0) {
    await notifyFailure(new Error("No audio data was recorded"), false);
    return;
  }

  let audioSaved = false;
  try {
    await savePendingRecording({
      blob,
      title: details.title,
      meetingId: null,
    });
    audioSaved = true;
    await updatePendingRecordingState(true);
    await processPendingRecording(details.token);
  } catch (error) {
    await notifyFailure(error, audioSaved);
  }
}

async function processPendingRecording(token) {
  const pending = await getPendingRecording();
  if (!pending) throw new Error("There is no saved recording to retry");
  if (!token) throw new Error("Please sign in again before retrying the upload");

  let meeting;
  if (pending.meetingId) {
    meeting = await apiRequest(
      `${API_BASE}/meetings/${pending.meetingId}`,
      { headers: { Authorization: `Bearer ${token}` } }
    );
  } else {
    meeting = await apiRequest(
      `${API_BASE}/meetings`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ title: pending.title, platform: "browser" }),
      },
      { attempts: 1 }
    );
    pending.meetingId = meeting.id;
    await savePendingRecording(pending);
  }

  if (!meeting.audio_path) {
    const formData = new FormData();
    formData.append("file", pending.blob, `meeting_${meeting.id}.webm`);
    await apiRequest(
      `${API_BASE}/meetings/${meeting.id}/upload-audio`,
      {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
        body: formData,
      },
      { timeoutMs: 300000 }
    );
    meeting.audio_path = "uploaded";
  }

  if (meeting.status === "completed") {
    await clearPendingRecording();
    chrome.runtime.sendMessage({
      type: "RECORDING_FINISHED",
      meetingId: meeting.id,
    });
    return;
  }

  if (!["processing", "transcribing", "extracting"].includes(meeting.status)) {
    try {
      await apiRequest(
        `${API_BASE}/meetings/${meeting.id}/process`,
        {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
        }
      );
    } catch (error) {
      if (!(error instanceof ApiResponseError) || error.status !== 409) throw error;
    }
  }

  await clearPendingRecording();
  chrome.runtime.sendMessage({
    type: "PROCESSING_STARTED",
    meetingId: meeting.id,
  });
}

class ApiResponseError extends Error {
  constructor(status) {
    super(`VisionMeet API returned HTTP ${status}`);
    this.status = status;
  }
}

async function apiRequest(url, options = {}, config = {}) {
  const attempts = config.attempts || 3;
  const timeoutMs = config.timeoutMs || 30000;
  let lastError;

  for (let attempt = 0; attempt < attempts; attempt += 1) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, {
        ...options,
        signal: controller.signal,
      });
      if (response.ok) return response.json();

      const error = new ApiResponseError(response.status);
      if (
        attempt + 1 >= attempts ||
        ![408, 429, 500, 502, 503, 504].includes(response.status)
      ) {
        throw error;
      }
      lastError = error;
    } catch (error) {
      lastError = error;
      const retryable =
        !(error instanceof ApiResponseError) ||
        [408, 429, 500, 502, 503, 504].includes(error.status);
      if (!retryable || attempt + 1 >= attempts) throw error;
    } finally {
      clearTimeout(timeout);
    }
    await new Promise((resolve) => setTimeout(resolve, 500 * 2 ** attempt));
  }

  throw lastError || new Error("VisionMeet request failed");
}

function openPendingDatabase() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(PENDING_DB_NAME, 1);
    request.onupgradeneeded = () => {
      request.result.createObjectStore(PENDING_STORE_NAME, { keyPath: "id" });
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error("Audio storage failed"));
  });
}

async function savePendingRecording(recording) {
  const database = await openPendingDatabase();
  await new Promise((resolve, reject) => {
    const transaction = database.transaction(PENDING_STORE_NAME, "readwrite");
    transaction.objectStore(PENDING_STORE_NAME).put({
      ...recording,
      id: PENDING_RECORDING_KEY,
    });
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error);
  });
  database.close();
}

async function getPendingRecording() {
  const database = await openPendingDatabase();
  const recording = await new Promise((resolve, reject) => {
    const request = database
      .transaction(PENDING_STORE_NAME, "readonly")
      .objectStore(PENDING_STORE_NAME)
      .get(PENDING_RECORDING_KEY);
    request.onsuccess = () => resolve(request.result || null);
    request.onerror = () => reject(request.error);
  });
  database.close();
  return recording;
}

async function clearPendingRecording() {
  const database = await openPendingDatabase();
  await new Promise((resolve, reject) => {
    const transaction = database.transaction(PENDING_STORE_NAME, "readwrite");
    transaction.objectStore(PENDING_STORE_NAME).delete(PENDING_RECORDING_KEY);
    transaction.oncomplete = resolve;
    transaction.onerror = () => reject(transaction.error);
    transaction.onabort = () => reject(transaction.error);
  });
  database.close();
  await updatePendingRecordingState(false);
}

async function updatePendingRecordingState(available) {
  const response = await chrome.runtime.sendMessage({
    type: "PENDING_RECORDING_STATE",
    available,
  });
  if (!response?.ok) throw new Error("Could not update saved recording state");
}

async function releaseRecordingResources() {
  mediaRecorder = null;
  recordingDetails = null;
  if (recordingStream) {
    recordingStream.getTracks().forEach((track) => track.stop());
    recordingStream = null;
  }
  if (microphoneStream) {
    microphoneStream.getTracks().forEach((track) => track.stop());
    microphoneStream = null;
  }
  if (recordingMixStream) {
    recordingMixStream.getTracks().forEach((track) => track.stop());
    recordingMixStream = null;
  }
  if (audioContext && audioContext.state !== "closed") {
    try {
      await audioContext.close();
    } catch {
      console.warn("Audio context cleanup failed");
    }
  }
  audioContext = null;
}

async function notifyFailure(error, pending) {
  await chrome.runtime.sendMessage({
    type: "RECORDING_FAILED",
    error: safeErrorMessage(error),
    pending,
  });
}

function safeErrorMessage(error) {
  return error instanceof ApiResponseError
    ? `VisionMeet request failed (HTTP ${error.status})`
    : error instanceof Error
      ? error.message
      : "Recording failed";
}
