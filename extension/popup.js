const API_BASE = "http://localhost:8000";
const WEB_BASE = "http://localhost:3000";

let mediaRecorder = null;
let audioChunks = [];
let stream = null;
let timerInterval = null;
let recordingStartTime = null;
let currentMeetingId = null;

// UI Elements
const stateSignedOut = document.getElementById("state-signed-out");
const stateReady = document.getElementById("state-ready");
const stateRecording = document.getElementById("state-recording");
const stateDone = document.getElementById("state-done");

const loginForm = document.getElementById("login-form");
const usernameInput = document.getElementById("username");
const passwordInput = document.getElementById("password");
const loginError = document.getElementById("login-error");
const userBadge = document.getElementById("user-badge");

const meetingTitleInput = document.getElementById("meeting-title");
const consentCheckbox = document.getElementById("consent-checkbox");
const microphoneCheckbox = document.getElementById("include-microphone");
const recordingStatus = document.getElementById("recording-status");
const btnStart = document.getElementById("btn-start");
const btnStop = document.getElementById("btn-stop");
const btnOpenWeb = document.getElementById("btn-open-web");
const btnReset = document.getElementById("btn-reset");
const btnRetryUpload = document.getElementById("btn-retry-upload");
const btnRetryProcessing = document.getElementById("btn-retry-processing");
const recordingError = document.getElementById("recording-error");
const processingTitle = document.getElementById("processing-title");
const processingSummary = document.getElementById("processing-summary");
const timerDisplay = document.getElementById("timer-display");
let processingPoll = null;
let processingPollInFlight = false;

function showState(view) {
  stateSignedOut.classList.add("hidden");
  stateReady.classList.add("hidden");
  stateRecording.classList.add("hidden");
  stateDone.classList.add("hidden");
  view.classList.remove("hidden");
}

async function getToken() {
  return new Promise((resolve) => {
    chrome.storage.local.get(["visionmeet_token", "visionmeet_user"], (res) => {
      resolve({
        token: res.visionmeet_token || null,
        user: res.visionmeet_user || null,
      });
    });
  });
}

async function setToken(token, user) {
  return new Promise((resolve) => {
    chrome.storage.local.set(
      { visionmeet_token: token, visionmeet_user: user },
      resolve
    );
  });
}

async function checkAuthAndState() {
  const { token, user } = await getToken();
  if (!token || !user) {
    userBadge.classList.add("hidden");
    showState(stateSignedOut);
    return;
  }

  userBadge.textContent = user.name;
  userBadge.classList.remove("hidden");

  // Check if a recording session was active
  chrome.storage.local.get(
    [
      "is_recording",
      "recording_start_time",
      "current_meeting_id",
      "processing_status",
      "recording_error",
      "pending_recording_available",
    ],
    async (data) => {
      if (data.recording_error && !data.pending_recording_available) {
        try {
          if (await hasPendingRecording()) {
            data.pending_recording_available = true;
            chrome.storage.local.set({ pending_recording_available: true });
          }
        } catch {
          console.warn("Could not check for a saved recording");
        }
      }

      recordingError.textContent = data.recording_error || "";
      recordingError.classList.toggle("hidden", !data.recording_error);
      btnRetryUpload.classList.toggle(
        "hidden",
        !data.pending_recording_available
      );
      if (data.is_recording && data.recording_start_time) {
        recordingStartTime = data.recording_start_time;
        currentMeetingId = data.current_meeting_id || null;
        startTimerTicker();
        showState(stateRecording);
      } else if (
        data.current_meeting_id &&
        ["processing", "completed", "failed"].includes(data.processing_status)
      ) {
        currentMeetingId = data.current_meeting_id;
        showProcessingState(data.processing_status);
      } else {
        showState(stateReady);
      }
    }
  );
}

function hasPendingRecording() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open("visionmeet-audio", 1);
    request.onupgradeneeded = () => {
      request.result.createObjectStore("recordings", { keyPath: "id" });
    };
    request.onerror = () => reject(request.error || new Error("Audio storage failed"));
    request.onsuccess = () => {
      const database = request.result;
      const read = database
        .transaction("recordings", "readonly")
        .objectStore("recordings")
        .get("pending");
      read.onsuccess = () => {
        database.close();
        resolve(Boolean(read.result));
      };
      read.onerror = () => {
        database.close();
        reject(read.error || new Error("Audio storage failed"));
      };
    };
  });
}

// Login submission
loginForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  loginError.classList.add("hidden");

  const username = usernameInput.value.trim();
  const password = passwordInput.value;

  try {
    const res = await fetch(`${API_BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });

    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || "Authentication failed");
    }

    const data = await res.json();
    const token = data.access_token;

    // Fetch user profile
    const profileRes = await fetch(`${API_BASE}/me`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    const user = await profileRes.json();

    await setToken(token, user);
    userBadge.textContent = user.name;
    userBadge.classList.remove("hidden");
    showState(stateReady);
  } catch (err) {
    loginError.textContent = err.message;
    loginError.classList.remove("hidden");
  }
});

// Consent checkbox validation
consentCheckbox.addEventListener("change", () => {
  btnStart.disabled = !consentCheckbox.checked;
});

function startTimerTicker() {
  if (timerInterval) clearInterval(timerInterval);
  updateTimer();
  timerInterval = setInterval(updateTimer, 1000);
}

function updateTimer() {
  if (!recordingStartTime) return;
  const now = Date.now();
  const diffSecs = Math.max(0, Math.floor((now - recordingStartTime) / 1000));
  const hrs = Math.floor(diffSecs / 3600);
  const mins = Math.floor((diffSecs % 3600) / 60);
  const secs = diffSecs % 60;
  timerDisplay.textContent = [
    String(hrs).padStart(2, "0"),
    String(mins).padStart(2, "0"),
    String(secs).padStart(2, "0"),
  ].join(":");
}

// Start capture in the persistent background/offscreen recording context.
btnStart.addEventListener("click", async () => {
  if (!consentCheckbox.checked) return;

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const { token } = await getToken();
  const title = meetingTitleInput.value.trim() || `Meeting on ${new Date().toLocaleDateString()}`;
  const includeMicrophone = microphoneCheckbox.checked;

  if (!tab?.id || !token) {
    loginError.textContent = "Please sign in before recording.";
    loginError.classList.remove("hidden");
    return;
  }

  try {
    if (includeMicrophone) {
      const permissionStream = await navigator.mediaDevices.getUserMedia({ audio: true });
      permissionStream.getTracks().forEach((track) => track.stop());
    }
    const response = await chrome.runtime.sendMessage({
      type: "START_RECORDING",
      tabId: tab.id,
      token,
      title,
      includeMicrophone,
    });

    if (!response?.ok) throw new Error(response?.error || "Could not start recording");
    recordingError.classList.add("hidden");
    chrome.storage.local.remove(["recording_error"]);
    recordingStartTime = Date.now();
    chrome.storage.local.set({
      is_recording: true,
      recording_start_time: recordingStartTime,
      current_meeting_id: null,
      processing_status: null,
    });
    recordingStatus.textContent = includeMicrophone
      ? "Recording tab and microphone audio"
      : "Recording tab audio";
    startTimerTicker();
    showState(stateRecording);
  } catch (error) {
    recordingError.textContent = error.message || "Could not start recording";
    recordingError.classList.remove("hidden");
  }
});

// Stop capture; the background/offscreen context handles the upload.
btnStop.addEventListener("click", async () => {
  if (timerInterval) clearInterval(timerInterval);

  btnStop.disabled = true;
  btnStop.textContent = "Processing and uploading...";

  try {
    const response = await chrome.runtime.sendMessage({ type: "STOP_RECORDING" });
    if (!response?.ok) throw new Error(response?.error || "Could not stop recording");
  } catch (error) {
    alert(error.message || "Could not stop recording");
    btnStop.disabled = false;
    btnStop.textContent = "Stop recording";
  }
});

btnRetryUpload.addEventListener("click", async () => {
  const { token } = await getToken();
  const response = await chrome.runtime.sendMessage({
    type: "RETRY_PENDING_RECORDING",
    token,
  });
  if (!response?.ok) {
    recordingError.textContent = response?.error || "Could not retry the saved recording";
    recordingError.classList.remove("hidden");
    return;
  }
  recordingError.classList.add("hidden");
  chrome.storage.local.set({ processing_status: "processing" });
  showProcessingState("processing");
});

btnRetryProcessing.addEventListener("click", async () => {
  const { token } = await getToken();
  if (!token || !currentMeetingId) return;
  try {
    const response = await fetch(`${API_BASE}/meetings/${currentMeetingId}/process`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok && response.status !== 409) {
      throw new Error(`Retry failed with status ${response.status}`);
    }
    chrome.storage.local.set({ processing_status: "processing" });
    showProcessingState("processing");
  } catch (error) {
    processingSummary.textContent = error.message || "Could not retry processing.";
  }
});

// Open meeting in web app
btnOpenWeb.addEventListener("click", async () => {
  const { token } = await getToken();
  const tokenParam = token ? `?token=${encodeURIComponent(token)}` : "";
  if (currentMeetingId) {
    chrome.tabs.create({ url: `${WEB_BASE}/meetings/${currentMeetingId}${tokenParam}` });
  } else {
    chrome.tabs.create({ url: `${WEB_BASE}/meetings${tokenParam}` });
  }
});

// Reset
btnReset.addEventListener("click", () => {
  currentMeetingId = null;
  recordingStartTime = null;
  consentCheckbox.checked = false;
  btnStart.disabled = true;
  meetingTitleInput.value = "";
  timerDisplay.textContent = "00:00:00";
  if (timerInterval) clearInterval(timerInterval);
  if (processingPoll) clearInterval(processingPoll);
  btnStop.disabled = false;
  btnStop.textContent = "Stop recording";
  chrome.storage.local.remove([
    "current_meeting_id",
    "is_recording",
    "recording_start_time",
    "processing_status",
    "recording_error",
  ]);
  showState(stateReady);
});

function showProcessingState(status) {
  showState(stateDone);
  btnRetryProcessing.classList.toggle("hidden", status !== "failed");
  if (status === "completed") {
    processingTitle.textContent = "Processing complete";
    processingSummary.textContent = "Transcript and extracted tasks are ready to review.";
  } else if (status === "failed") {
    processingTitle.textContent = "Processing failed";
    processingSummary.textContent =
      "The saved audio is still available. Retry processing or review the meeting.";
  } else {
    processingTitle.textContent = "Audio uploaded";
    processingSummary.textContent = "Transcription and task extraction are running.";
    startProcessingPoll();
  }
}

function startProcessingPoll() {
  if (processingPoll) clearInterval(processingPoll);
  processingPoll = setInterval(pollMeetingStatus, 3000);
  pollMeetingStatus();
}

async function pollMeetingStatus() {
  if (processingPollInFlight || !currentMeetingId) return;
  processingPollInFlight = true;
  try {
    const { token } = await getToken();
    if (!token) return;
    const response = await fetch(`${API_BASE}/meetings/${currentMeetingId}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok) return;
    const meeting = await response.json();
    if (["completed", "failed"].includes(meeting.status)) {
      chrome.storage.local.set({ processing_status: meeting.status });
      if (processingPoll) clearInterval(processingPoll);
      showProcessingState(meeting.status);
    }
  } catch {
    // Keep polling; transient connection failures do not change meeting state.
  } finally {
    processingPollInFlight = false;
  }
}

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName !== "local") return;
  if (changes.recording_error) {
    recordingError.textContent = changes.recording_error.newValue || "";
    recordingError.classList.toggle("hidden", !recordingError.textContent);
    if (recordingError.textContent) showState(stateReady);
  }
  if (changes.pending_recording_available) {
    btnRetryUpload.classList.toggle(
      "hidden",
      !changes.pending_recording_available.newValue
    );
  }
  if (changes.current_meeting_id?.newValue) {
    currentMeetingId = changes.current_meeting_id.newValue;
  }
  if (changes.processing_status?.newValue) {
    showProcessingState(changes.processing_status.newValue);
  }
});

// Initial boot
checkAuthAndState();
