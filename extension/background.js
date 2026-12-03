const API_BASE = "http://localhost:8000";
const OFFSCREEN_PATH = "offscreen.html";

async function ensureOffscreenDocument() {
  const contexts = await chrome.runtime.getContexts({
    contextTypes: ["OFFSCREEN_DOCUMENT"],
    documentUrls: [chrome.runtime.getURL(OFFSCREEN_PATH)],
  });

  if (contexts.length === 0) {
    await chrome.offscreen.createDocument({
      url: OFFSCREEN_PATH,
      reasons: ["USER_MEDIA"],
      justification: "Record meeting audio after the popup closes",
    });
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.target === "OFFSCREEN") return;

  if (message.type === "START_RECORDING") {
    startRecording(message)
      .then(() => sendResponse({ ok: true }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message.type === "STOP_RECORDING") {
    ensureOffscreenDocument()
      .then(() =>
        chrome.runtime.sendMessage({
          type: "STOP_RECORDING",
          target: "OFFSCREEN",
        })
      )
      .then((response) => {
        if (!response?.ok) throw new Error(response?.error || "No active recording");
        sendResponse({ ok: true });
      })
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message.type === "RETRY_PENDING_RECORDING") {
    ensureOffscreenDocument()
      .then(() =>
        chrome.runtime.sendMessage({
          type: "RETRY_PENDING_RECORDING",
          target: "OFFSCREEN",
          token: message.token,
        })
      )
      .then((response) => {
        if (!response?.ok) throw new Error(response?.error || "Retry could not start");
        sendResponse({ ok: true });
      })
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
});

async function startRecording({ tabId, token, title, includeMicrophone }) {
  await ensureOffscreenDocument();
  const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tabId });
  const response = await chrome.runtime.sendMessage({
    type: "START_RECORDING",
    target: "OFFSCREEN",
    streamId,
    token,
    title,
    includeMicrophone,
  });
  if (!response?.ok) throw new Error(response?.error || "Could not start recording");
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message.type === "PENDING_RECORDING_STATE") {
    chrome.storage.local.set(
      { pending_recording_available: Boolean(message.available) },
      () => sendResponse({ ok: !chrome.runtime.lastError })
    );
    return true;
  }

  if (message.type === "PROCESSING_STARTED") {
    chrome.storage.local.set({
      current_meeting_id: message.meetingId,
      processing_status: "processing",
      pending_recording_available: false,
    });
    chrome.storage.local.remove(["is_recording", "recording_start_time"]);
  }

  if (message.type === "RECORDING_FINISHED") {
    chrome.storage.local.set({
      current_meeting_id: message.meetingId,
      processing_status: "completed",
      pending_recording_available: false,
    });
    chrome.storage.local.remove(["is_recording", "recording_start_time"]);
  }

  if (message.type === "PROCESSING_FAILED") {
    chrome.storage.local.set({
      current_meeting_id: message.meetingId,
      processing_status: "failed",
      recording_error: message.error,
      pending_recording_available: false,
    });
  }

  if (message.type === "RECORDING_FAILED") {
    chrome.storage.local.set({
      recording_error: message.error,
      pending_recording_available: Boolean(message.pending),
    });
    chrome.storage.local.remove(["is_recording", "recording_start_time"]);
  }
});
