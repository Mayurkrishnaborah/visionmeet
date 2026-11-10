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
      .then(() => chrome.runtime.sendMessage({ type: "STOP_RECORDING", target: "OFFSCREEN" }))
      .then(() => sendResponse({ ok: true }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }
});

async function startRecording({ tabId, token, title }) {
  await ensureOffscreenDocument();
  const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tabId });
  await chrome.runtime.sendMessage({
    type: "START_RECORDING",
    target: "OFFSCREEN",
    streamId,
    token,
    title,
  });
}

chrome.runtime.onMessage.addListener((message) => {
  if (message.type === "RECORDING_FINISHED") {
    chrome.storage.local.set({ current_meeting_id: message.meetingId });
    chrome.storage.local.remove(["is_recording", "recording_start_time"]);
  }

  if (message.type === "RECORDING_FAILED") {
    chrome.storage.local.set({ recording_error: message.error });
    chrome.storage.local.remove(["is_recording", "recording_start_time"]);
  }
});
