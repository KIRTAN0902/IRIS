const TOKEN_KEY = "iris_api_token";

document.addEventListener("DOMContentLoaded", async () => {
  const input = document.getElementById("token");
  const saveBtn = document.getElementById("save");
  const statusEl = document.getElementById("status");

  try {
    const data = await chrome.storage.local.get(TOKEN_KEY);
    if (typeof data[TOKEN_KEY] === "string" && data[TOKEN_KEY].trim()) {
      input.value = data[TOKEN_KEY].trim();
      statusEl.textContent = "Token configured.";
    }
  } catch {
    statusEl.textContent = "Storage unavailable.";
  }

  saveBtn.addEventListener("click", async () => {
    const token = (input.value || "").trim();
    if (!token) {
      await chrome.storage.local.remove(TOKEN_KEY);
      statusEl.textContent = "Token cleared.";
      return;
    }
    await chrome.storage.local.set({ [TOKEN_KEY]: token });
    statusEl.textContent = "Token saved locally.";
  });
});
