const state = {
    selectedDeviceUdn: null,
    devices: [],
    airplayPairingId: null,
};

let messageTimer = null;

function showMessage(text, isError = false) {
    const box = document.getElementById("message");
    if (!box) {
        return;
    }
    box.textContent = text;
    box.classList.add("show");
    box.classList.toggle("error", isError);
    if (messageTimer) {
        clearTimeout(messageTimer);
    }
    messageTimer = setTimeout(() => {
        box.classList.remove("show");
    }, 3000);
}

function showApiError(err) {
    if (err?.code === "AIRPLAY_PAIRING_REQUIRED") {
        showMessage("Device requires pairing. Use AirPlay Pairing panel first.", true);
        return;
    }
    showMessage(err?.message || "Request failed.", true);
}

async function apiRequest(url, options = {}) {
    const response = await fetch(url, {
        credentials: "same-origin",
        ...options,
    });

    let payload = null;
    try {
        payload = await response.json();
    } catch (_err) {
        payload = null;
    }

    if (response.status === 401) {
        window.location.href = "/login";
        throw new Error("Unauthorized");
    }

    if (!response.ok || !payload || payload.ok !== true) {
        const message = payload?.error?.message || `Request failed: ${response.status}`;
        const error = new Error(message);
        error.code = payload?.error?.code || "REQUEST_FAILED";
        error.status = response.status;
        throw error;
    }

    return payload.data;
}

function ensureSelectedDevice() {
    if (!state.selectedDeviceUdn) {
        showMessage("Please select an online device first.", true);
        return null;
    }
    return state.selectedDeviceUdn;
}

function selectedDevice() {
    return state.devices.find((item) => item.udn === state.selectedDeviceUdn) || null;
}

function syncControlAvailability() {
    const controlHint = document.getElementById("control-hint");
    const device = selectedDevice();
    const isAirPlay2 = Boolean(device && device.protocol === "airplay2");
    const volumeBtn = document.getElementById("control-volume");
    const muteBtn = document.getElementById("control-mute");
    const volumeInput = document.getElementById("volume-value");
    const muteInput = document.getElementById("mute-value");

    [volumeBtn, muteBtn, volumeInput, muteInput].forEach((elem) => {
        if (elem instanceof HTMLElement) {
            elem.disabled = isAirPlay2;
        }
    });

    if (controlHint) {
        controlHint.textContent = isAirPlay2
            ? "Current device is AirPlay2: volume/mute is disabled in this app."
            : "";
    }
}

function syncPairingPanel() {
    const device = selectedDevice();
    const isAirPlay2 = Boolean(device && device.protocol === "airplay2");
    const startBtn = document.getElementById("airplay-pair-start");
    const finishBtn = document.getElementById("airplay-pair-finish");
    const cancelBtn = document.getElementById("airplay-pair-cancel");
    const hint = document.getElementById("airplay-pair-hint");
    const session = document.getElementById("airplay-pair-session");
    const hasSession = Boolean(state.airplayPairingId);

    if (startBtn instanceof HTMLElement) {
        startBtn.disabled = !isAirPlay2;
    }
    if (finishBtn instanceof HTMLElement) {
        finishBtn.disabled = !isAirPlay2 || !hasSession;
    }
    if (cancelBtn instanceof HTMLElement) {
        cancelBtn.disabled = !hasSession;
    }
    if (hint) {
        if (!device) {
            hint.textContent = "Select an AirPlay2 device to pair.";
        } else if (!isAirPlay2) {
            hint.textContent = "Selected device is not AirPlay2.";
        } else if (device.airplay_paired) {
            hint.textContent = "Device is paired.";
        } else {
            hint.textContent = "Device is not paired yet.";
        }
    }
    if (session) {
        session.textContent = hasSession
            ? `Active pairing session: ${state.airplayPairingId}`
            : "";
    }
}

function renderDevices(devices) {
    state.devices = devices;
    const list = document.getElementById("device-list");
    if (!list) {
        return;
    }
    list.innerHTML = "";

    if (!devices.length) {
        const li = document.createElement("li");
        li.textContent = "No DLNA/AirPlay devices found.";
        list.appendChild(li);
        state.selectedDeviceUdn = null;
        syncControlAvailability();
        syncPairingPanel();
        return;
    }

    const hasCurrent = devices.some((item) => item.udn === state.selectedDeviceUdn);
    if (!hasCurrent) {
        const firstOnline = devices.find((item) => item.online);
        state.selectedDeviceUdn = firstOnline ? firstOnline.udn : devices[0].udn;
    }

    devices.forEach((device) => {
        const li = document.createElement("li");
        const wrapper = document.createElement("label");
        wrapper.className = "device-item";

        const radio = document.createElement("input");
        radio.type = "radio";
        radio.name = "device-udn";
        radio.value = device.udn;
        radio.checked = device.udn === state.selectedDeviceUdn;
        radio.disabled = !device.online;

        const text = document.createElement("span");
        const protocol = String(device.protocol || "dlna");
        const pairing = protocol === "airplay2"
            ? device.airplay_paired
                ? "Paired"
                : "Not paired"
            : "";
        const pairText = pairing ? ` | ${pairing}` : "";
        const ipText = device.ip ? ` @ ${device.ip}` : "";
        text.textContent = `${device.friendly_name} (${protocol.toUpperCase()})${pairText}${ipText}`;

        const status = document.createElement("span");
        status.className = `status ${device.online ? "" : "offline"}`;
        status.textContent = device.online ? "Online" : "Offline";

        wrapper.appendChild(radio);
        wrapper.appendChild(text);
        wrapper.appendChild(status);
        li.appendChild(wrapper);
        list.appendChild(li);
    });

    syncControlAvailability();
    syncPairingPanel();
}

function renderRecentSources(sources) {
    const list = document.getElementById("recent-list");
    if (!list) {
        return;
    }
    list.innerHTML = "";
    if (!sources.length) {
        const li = document.createElement("li");
        li.textContent = "No history";
        list.appendChild(li);
        return;
    }

    sources.forEach((item) => {
        const li = document.createElement("li");
        li.className = "recent-item";

        const title = document.createElement("span");
        title.textContent = `${item.kind} | ${item.title}`;

        const button = document.createElement("button");
        button.type = "button";
        button.textContent = "Cast again";
        button.dataset.value = item.value;
        button.dataset.title = item.title;

        li.appendChild(title);
        li.appendChild(button);
        list.appendChild(li);
    });
}

function renderScanSubnets(subnets) {
    const field = document.getElementById("scan-subnets");
    if (!(field instanceof HTMLTextAreaElement)) {
        return;
    }
    field.value = Array.isArray(subnets) ? subnets.join("\n") : "";
}

async function loadDevices() {
    const data = await apiRequest("/api/devices");
    renderDevices(data.devices || []);
}

async function discoverDevices() {
    const data = await apiRequest("/api/discover", { method: "POST" });
    renderDevices(data.devices || []);
    showMessage(`Scan completed. Devices: ${(data.devices || []).length}`);
}

async function loadScanSubnets() {
    const data = await apiRequest("/api/settings/scan-subnets");
    renderScanSubnets(data.subnets || []);
}

async function saveScanSubnets(rawValue) {
    const data = await apiRequest("/api/settings/scan-subnets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subnets: rawValue }),
    });
    renderScanSubnets(data.subnets || []);
    renderDevices(data.devices || []);
    showMessage("Scan subnets updated and discovery refreshed.");
}

async function loadRecentSources() {
    const data = await apiRequest("/api/recent-sources");
    renderRecentSources(data.sources || []);
}

async function castUrl(url, title = "") {
    const deviceUdn = ensureSelectedDevice();
    if (!deviceUdn) {
        return;
    }

    await apiRequest("/api/cast/url", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            device_udn: deviceUdn,
            url,
            title,
        }),
    });
    showMessage("Cast command sent.");
    await loadRecentSources();
}

async function sendControl(path, extraPayload = {}) {
    const deviceUdn = ensureSelectedDevice();
    if (!deviceUdn) {
        return;
    }

    await apiRequest(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            device_udn: deviceUdn,
            ...extraPayload,
        }),
    });
    showMessage("Control command sent.");
}

async function startAirPlayPairing() {
    const device = selectedDevice();
    if (!device || device.protocol !== "airplay2") {
        showMessage("Please select an AirPlay2 device first.", true);
        return;
    }
    const data = await apiRequest("/api/airplay/pair/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ device_udn: device.udn }),
    });
    state.airplayPairingId = data.pairing_id || null;
    syncPairingPanel();
    showMessage(
        data.device_provides_pin
            ? "Pairing started. Enter PIN shown on device."
            : "Pairing started. Enter PIN and click Finish.",
    );
}

async function finishAirPlayPairing(pin) {
    if (!state.airplayPairingId) {
        showMessage("No active pairing session.", true);
        return;
    }
    await apiRequest("/api/airplay/pair/finish", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            pairing_id: state.airplayPairingId,
            pin,
        }),
    });
    state.airplayPairingId = null;
    syncPairingPanel();
    await loadDevices();
    showMessage("Pairing completed.");
}

async function cancelAirPlayPairing() {
    if (!state.airplayPairingId) {
        showMessage("No active pairing session.", true);
        return;
    }
    await apiRequest("/api/airplay/pair/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            pairing_id: state.airplayPairingId,
        }),
    });
    state.airplayPairingId = null;
    syncPairingPanel();
    showMessage("Pairing cancelled.");
}

function bindEvents() {
    const deviceList = document.getElementById("device-list");
    if (deviceList) {
        deviceList.addEventListener("change", (event) => {
            const target = event.target;
            if (target instanceof HTMLInputElement && target.name === "device-udn") {
                if (state.selectedDeviceUdn !== target.value) {
                    state.airplayPairingId = null;
                }
                state.selectedDeviceUdn = target.value;
                syncControlAvailability();
                syncPairingPanel();
            }
        });
    }

    const discoverBtn = document.getElementById("discover-btn");
    if (discoverBtn) {
        discoverBtn.addEventListener("click", async () => {
            try {
                await discoverDevices();
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const refreshBtn = document.getElementById("refresh-devices-btn");
    if (refreshBtn) {
        refreshBtn.addEventListener("click", async () => {
            try {
                await loadDevices();
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const subnetForm = document.getElementById("subnet-form");
    if (subnetForm) {
        subnetForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            const field = document.getElementById("scan-subnets");
            if (!(field instanceof HTMLTextAreaElement)) {
                return;
            }
            try {
                await saveScanSubnets(field.value || "");
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const uploadForm = document.getElementById("upload-form");
    if (uploadForm) {
        uploadForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            const deviceUdn = ensureSelectedDevice();
            if (!deviceUdn) {
                return;
            }

            const fileInput = document.getElementById("upload-file");
            if (!(fileInput instanceof HTMLInputElement) || !fileInput.files?.length) {
                showMessage("Please select a file first.", true);
                return;
            }

            const formData = new FormData();
            formData.append("device_udn", deviceUdn);
            formData.append("file", fileInput.files[0]);

            try {
                const data = await apiRequest("/api/cast/upload", {
                    method: "POST",
                    body: formData,
                });
                showMessage(`Casting: ${data.title}`);
                fileInput.value = "";
                await loadRecentSources();
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const urlForm = document.getElementById("url-form");
    if (urlForm) {
        urlForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            const urlInput = document.getElementById("video-url");
            const titleInput = document.getElementById("video-title");
            if (!(urlInput instanceof HTMLInputElement) || !urlInput.value.trim()) {
                showMessage("Please enter a video URL.", true);
                return;
            }

            try {
                await castUrl(
                    urlInput.value.trim(),
                    titleInput instanceof HTMLInputElement ? titleInput.value.trim() : "",
                );
                urlInput.value = "";
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const controlPlay = document.getElementById("control-play");
    if (controlPlay) {
        controlPlay.addEventListener("click", async () => {
            try {
                await sendControl("/api/control/play");
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const controlPause = document.getElementById("control-pause");
    if (controlPause) {
        controlPause.addEventListener("click", async () => {
            try {
                await sendControl("/api/control/pause");
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const controlStop = document.getElementById("control-stop");
    if (controlStop) {
        controlStop.addEventListener("click", async () => {
            try {
                await sendControl("/api/control/stop");
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const volumeInput = document.getElementById("volume-value");
    const volumeLabel = document.getElementById("volume-label");
    if (volumeInput && volumeLabel) {
        volumeInput.addEventListener("input", () => {
            volumeLabel.textContent = String(volumeInput.value);
        });
    }

    const controlSeek = document.getElementById("control-seek");
    if (controlSeek) {
        controlSeek.addEventListener("click", async () => {
            const seekInput = document.getElementById("seek-sec");
            if (!(seekInput instanceof HTMLInputElement)) {
                return;
            }
            const value = Number.parseInt(seekInput.value, 10);
            if (Number.isNaN(value) || value < 0) {
                showMessage("Seek seconds must be an integer >= 0.", true);
                return;
            }
            try {
                await sendControl("/api/control/seek", { position_sec: value });
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const controlVolume = document.getElementById("control-volume");
    if (controlVolume && volumeInput instanceof HTMLInputElement) {
        controlVolume.addEventListener("click", async () => {
            const value = Number.parseInt(volumeInput.value, 10);
            try {
                await sendControl("/api/control/volume", { volume: value });
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const controlMute = document.getElementById("control-mute");
    if (controlMute) {
        controlMute.addEventListener("click", async () => {
            const muteInput = document.getElementById("mute-value");
            if (!(muteInput instanceof HTMLInputElement)) {
                return;
            }
            const mute = Boolean(muteInput.checked);
            try {
                await sendControl("/api/control/mute", { mute });
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const pairStart = document.getElementById("airplay-pair-start");
    if (pairStart) {
        pairStart.addEventListener("click", async () => {
            try {
                await startAirPlayPairing();
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const pairFinish = document.getElementById("airplay-pair-finish");
    if (pairFinish) {
        pairFinish.addEventListener("click", async () => {
            const pinInput = document.getElementById("airplay-pin");
            if (!(pinInput instanceof HTMLInputElement) || !pinInput.value.trim()) {
                showMessage("PIN is required.", true);
                return;
            }
            try {
                await finishAirPlayPairing(pinInput.value.trim());
                pinInput.value = "";
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const pairCancel = document.getElementById("airplay-pair-cancel");
    if (pairCancel) {
        pairCancel.addEventListener("click", async () => {
            try {
                await cancelAirPlayPairing();
            } catch (err) {
                showApiError(err);
            }
        });
    }

    const recentList = document.getElementById("recent-list");
    if (recentList) {
        recentList.addEventListener("click", async (event) => {
            const target = event.target;
            if (!(target instanceof HTMLButtonElement)) {
                return;
            }
            const value = target.dataset.value;
            if (!value) {
                return;
            }
            try {
                await castUrl(value, target.dataset.title || "Recent Source");
            } catch (err) {
                showApiError(err);
            }
        });
    }
}

async function bootstrap() {
    bindEvents();
    try {
        await Promise.all([loadDevices(), loadRecentSources(), loadScanSubnets()]);
    } catch (err) {
        showApiError(err);
    }
    syncControlAvailability();
    syncPairingPanel();

    const pollEveryMs = Number(window.VIDEODROP_CONFIG?.pollIntervalMs || 10000);
    window.setInterval(async () => {
        try {
            await loadDevices();
        } catch (_err) {
            // ignore polling errors
        }
    }, pollEveryMs);
}

void bootstrap();
