(function () {
    'use strict';

    var CONFIG_URL = '/api/monitoring/browser/config';
    var CONSENT_URL = '/api/monitoring/browser/consent';
    var SESSION_URL = '/api/monitoring/browser/session';
    var REGISTER_URL = '/api/agents/register';
    var EVENTS_URL = '/api/events';
    var FACE_PENDING_URL = '/api/monitoring/browser/face-snapshot-pending';
    var FACE_UPLOAD_URL = '/api/monitoring/browser/face-snapshot';
    var FACE_API_URL = 'https://cdn.jsdelivr.net/npm/face-api.js@0.22.2/dist/face-api.min.js';
    var FACE_MODEL_URL = 'https://cdn.jsdelivr.net/npm/@vladmandic/face-api/model/';

    var state = {
        initialized: false,
        config: null,
        employeeId: null,
        token: null,
        agentId: null,
        policy: null,
        active: false,
        paused: false,
        timer: null,
        heartbeatSeconds: 15,
        policyVersion: '1.0',
        lastInputAt: Date.now(),
        inputTimes: [],
        activityBound: false,
        cameraStream: null,
        video: null,
        cameraEnabled: false,
        cameraPermission: 'not_requested',
        modelsLoaded: false,
        lastFrameAt: 0,
        faceDetected: null,
        eyesClosedRatio: null,
        noFaceSince: 0,
        eyesClosedSince: 0,
        idleThresholdSeconds: 300,
        faceSnapshotTimer: null,
        faceRequestInFlight: false
    };

    function csrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content) return meta.content;
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : '';
    }

    async function sessionFetch(url, options) {
        options = options || {};
        var init = {
            method: options.method || 'GET',
            credentials: 'same-origin',
            cache: 'no-store',
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'X-CSRFToken': csrfToken()
            }
        };
        if (options.data && init.method !== 'GET') {
            init.headers['Content-Type'] = 'application/json';
            init.body = JSON.stringify(options.data);
        }
        var response = await fetch(url, init);
        var data = {};
        try {
            data = await response.json();
        } catch (error) {
            data = {};
        }
        if (!response.ok || data.ok === false) {
            var failure = new Error(data.error || data.message || ('HTTP ' + response.status));
            failure.status = response.status;
            failure.payload = data;
            throw failure;
        }
        return data;
    }

    function tokenCacheKey() {
        return 'ccBrowserMonitoringToken:' + (state.employeeId || 'unknown');
    }

    function readTokenCache() {
        try {
            return JSON.parse(localStorage.getItem(tokenCacheKey()) || 'null');
        } catch (error) {
            return null;
        }
    }

    function writeTokenCache(data) {
        try {
            localStorage.setItem(tokenCacheKey(), JSON.stringify({
                token: data.token,
                agent_id: data.agent_id,
                employee_id: data.employee_id,
                expires_at: Date.now() + (Number(data.expires_in) * 1000)
            }));
        } catch (error) {
            return;
        }
    }

    async function ensureToken(force) {
        var cached = readTokenCache();
        var valid = cached && cached.token && cached.employee_id === state.employeeId
            && Number(cached.expires_at) > (Date.now() + 30000);
        if (valid && !force) {
            state.token = cached.token;
            state.agentId = cached.agent_id;
            return;
        }
        var data = await sessionFetch(SESSION_URL, { method: 'POST' });
        state.token = data.token;
        state.agentId = data.agent_id;
        state.policy = data.policy || {};
        writeTokenCache(data);
    }

    async function postToken(url, payload) {
        var send = function (token) {
            return fetch(url, {
                method: 'POST',
                credentials: 'omit',
                cache: 'no-store',
                headers: {
                    'X-Requested-With': 'XMLHttpRequest',
                    'Content-Type': 'application/json',
                    'Authorization': 'Bearer ' + token
                },
                body: JSON.stringify(payload)
            });
        };
        var response = await send(state.token);
        if (response.status === 401) {
            await ensureToken(true);
            response = await send(state.token);
        }
        var data = {};
        try {
            data = await response.json();
        } catch (error) {
            data = {};
        }
        if (!response.ok || data.ok === false) {
            var failure = new Error(data.error || data.message || ('HTTP ' + response.status));
            failure.status = response.status;
            failure.payload = data;
            throw failure;
        }
        return data;
    }

    async function agentFetch(url, options) {
        options = options || {};
        var send = function (token) {
            var init = {
                method: options.method || 'GET',
                credentials: 'omit',
                cache: 'no-store',
                headers: {
                    'X-Requested-With': 'XMLHttpRequest',
                    'Authorization': 'Bearer ' + token
                }
            };
            if (options.data && init.method !== 'GET') {
                init.headers['Content-Type'] = 'application/json';
                init.body = JSON.stringify(options.data);
            }
            return fetch(url, init);
        };
        var response = await send(state.token);
        if (response.status === 401) {
            await ensureToken(true);
            response = await send(state.token);
        }
        var data = {};
        try {
            data = await response.json();
        } catch (error) {
            data = {};
        }
        if (!response.ok || data.ok === false) {
            var failure = new Error(data.error || data.message || ('HTTP ' + response.status));
            failure.status = response.status;
            failure.payload = data;
            throw failure;
        }
        return data;
    }

    function ensureControls() {
        var panel = document.getElementById('cc-browser-monitor');
        if (!panel) {
            panel = document.createElement('div');
            panel.id = 'cc-browser-monitor';
            panel.setAttribute('data-monitoring-ui', '1');
            panel.style.cssText = 'position:fixed;left:12px;bottom:12px;z-index:1040;max-width:300px;background:#fff;border:1px solid #dee2e6;border-radius:8px;padding:8px 10px;box-shadow:0 2px 10px rgba(0,0,0,.18);font-size:12px';
            document.body.appendChild(panel);
        }
        if (!document.getElementById('cc-mon-state')) {
            panel.innerHTML = '<div class="d-flex flex-wrap align-items-center gap-2">'
                + '<span class="fw-semibold">Monitoring</span>'
                + '<span id="cc-mon-state" class="badge bg-secondary">Off</span>'
                + '</div>'
                + '<div id="cc-mon-reason" class="small text-muted mt-1 d-none"></div>';
        }
        return panel;
    }

    function setStatus(text, kind) {
        var el = document.getElementById('cc-mon-state');
        if (!el) return;
        el.textContent = text;
        el.className = 'badge bg-' + (kind || 'secondary');
    }

    function reasonLabel(reason) {
        var labels = {
            employee_inactive: 'Employee account is inactive.',
            employee_unauthorized: 'Employee is not authorized for monitoring.',
            password_change_required: 'Password change is required before monitoring.',
            employee_profile_required: 'No employee profile is linked to this account.',
            monitoring_not_available: 'Monitoring is not available.'
        };
        return labels[reason] || (reason ? String(reason).replaceAll('_', ' ') : '');
    }

    function setReason(reason) {
        var el = document.getElementById('cc-mon-reason');
        if (!el) return;
        if (!reason) {
            el.textContent = '';
            el.classList.add('d-none');
            return;
        }
        el.textContent = reasonLabel(reason);
        el.classList.remove('d-none');
    }

    function show(id, visible) {
        var el = document.getElementById(id);
        if (el) el.classList.toggle('d-none', !visible);
    }

    function trackInput() {
        var now = Date.now();
        state.lastInputAt = now;
        state.inputTimes.push(now);
        state.inputTimes = state.inputTimes.filter(function (time) {
            return now - time <= 60000;
        });
    }

    function bindActivity() {
        if (state.activityBound) return;
        state.activityBound = true;
        ['keydown', 'mousemove', 'mousedown', 'scroll', 'touchstart', 'wheel'].forEach(function (name) {
            document.addEventListener(name, trackInput, { passive: true });
        });
        document.addEventListener('visibilitychange', function () {
            if (document.visibilityState === 'visible') trackInput();
            if (state.active) sendHeartbeat().catch(function () {});
        });
        window.addEventListener('focus', trackInput);
    }

    function loadScript(src) {
        return new Promise(function (resolve, reject) {
            if (window.faceapi) {
                resolve(true);
                return;
            }
            var existing = document.querySelector('script[data-cc-face-api="1"]');
            if (existing) {
                if (window.faceapi) resolve(true);
                else existing.addEventListener('load', function () { resolve(true); });
                return;
            }
            var script = document.createElement('script');
            script.src = src;
            script.async = true;
            script.setAttribute('data-cc-face-api', '1');
            script.onload = function () { resolve(true); };
            script.onerror = function () { reject(new Error('face-api unavailable')); };
            document.head.appendChild(script);
        });
    }

    async function loadModels() {
        if (state.modelsLoaded && window.faceapi) return true;
        await loadScript(FACE_API_URL);
        if (!window.faceapi) throw new Error('face-api unavailable');
        await window.faceapi.nets.tinyFaceDetector.loadFromUri(FACE_MODEL_URL);
        await window.faceapi.nets.faceLandmark68Net.loadFromUri(FACE_MODEL_URL);
        state.modelsLoaded = true;
        return true;
    }

    function eyeOpenRatio(points) {
        function distance(a, b) {
            return Math.hypot(a.x - b.x, a.y - b.y);
        }
        var width = distance(points[0], points[3]) || 1;
        return (distance(points[1], points[5]) + distance(points[2], points[4])) / (2 * width);
    }

    function eyesClosedRatio(landmarks) {
        try {
            var left = eyeOpenRatio(landmarks.getLeftEye());
            var right = eyeOpenRatio(landmarks.getRightEye());
            return (left + right) / 2;
        } catch (error) {
            return null;
        }
    }

    async function analyzeCamera() {
        if (!state.cameraStream || !state.video || !window.faceapi || !state.modelsLoaded) return;
        var now = Date.now();
        if (now - state.lastFrameAt < 1000) return;
        state.lastFrameAt = now;
        try {
            var detections = await window.faceapi.detectAllFaces(
                state.video,
                new window.faceapi.TinyFaceDetectorOptions()
            ).withFaceLandmarks();
            if (!detections.length) {
                state.faceDetected = false;
                state.eyesClosedRatio = null;
                state.eyesClosedSince = 0;
                if (!state.noFaceSince) state.noFaceSince = now;
                return;
            }
            state.faceDetected = true;
            state.noFaceSince = 0;
            state.eyesClosedRatio = eyesClosedRatio(detections[0].landmarks);
            var closed = state.eyesClosedRatio !== null && state.eyesClosedRatio < 0.2;
            if (closed) {
                if (!state.eyesClosedSince) state.eyesClosedSince = now;
            } else {
                state.eyesClosedSince = 0;
            }
        } catch (error) {
            state.faceDetected = null;
            state.eyesClosedRatio = null;
        }
    }

    function buildPayload() {
        var now = Date.now();
        var idleSeconds = Math.max(0, Math.floor((now - state.lastInputAt) / 1000));
        var hidden = document.visibilityState !== 'visible';
        var focused = document.hasFocus();
        var cameraMode = state.cameraStream && !state.paused ? 'on' : 'off';
        var status = 'working_present';
        var confidence = state.cameraStream ? 0.8 : 0.5;
        var reason = 'browser_session_presence';

        if (state.paused) {
            status = 'working_present';
            confidence = 0.3;
            reason = 'paused_by_employee';
        } else if (hidden) {
            status = 'away_from_desk';
            confidence = 0.35;
            reason = 'browser_tab_hidden';
        } else if (idleSeconds >= state.idleThresholdSeconds) {
            status = 'computer_idle';
            confidence = 0.7;
            reason = 'browser_no_input';
        } else if (state.cameraEnabled && state.cameraPermission === 'denied') {
            status = 'camera_unavailable';
            confidence = 0.9;
            reason = 'camera_permission_denied';
        } else if (cameraMode === 'on' && state.faceDetected === false
                && state.noFaceSince && (now - state.noFaceSince) > 60000) {
            status = 'no_person_detected';
            confidence = 0.6;
            reason = 'no_face_detected_browser';
        } else if (cameraMode === 'on' && state.eyesClosedSince
                && (now - state.eyesClosedSince) > 8000) {
            status = 'possibly_sleeping';
            confidence = 0.65;
            reason = 'eyes_closed_browser';
        }

        return {
            agent_id: state.agentId,
            employee_id: state.employeeId,
            status: status,
            confidence: confidence,
            observed_at: new Date().toISOString(),
            camera_available: cameraMode === 'on',
            monitoring_active: !state.paused,
            paused: state.paused,
            computer_activity: {
                idle_seconds: idleSeconds,
                active_window: '',
                is_idle: status === 'computer_idle',
                source: 'browser',
                visibility: document.visibilityState,
                focused: focused,
                input_events_last_60s: state.inputTimes.length
            },
            details: {
                source: 'browser',
                browser_visibility: document.visibilityState,
                has_focus: focused,
                camera_mode: cameraMode,
                camera_permission: state.cameraPermission,
                face_detected: state.faceDetected,
                eyes_closed_ratio: state.eyesClosedRatio,
                screen_sharing: false,
                reason: reason
            }
        };
    }

    async function sendHeartbeat() {
        if (!state.active || !state.token) return;
        await analyzeCamera();
        var payload = buildPayload();
        try {
            await postToken(EVENTS_URL, payload);
            if (state.paused) setStatus('Paused', 'warning');
            else if (state.cameraStream) setStatus('Active (camera)', 'success');
            else setStatus('Active', 'success');
        } catch (error) {
            if (error.status === 401 || error.status === 403) {
                await stop();
                setStatus('Access revoked', 'danger');
                return;
            }
            setStatus('Offline', 'danger');
        }
    }

    function scheduleHeartbeat() {
        if (state.timer) clearInterval(state.timer);
        var seconds = Math.max(5, state.heartbeatSeconds || 15);
        state.timer = setInterval(function () {
            sendHeartbeat().catch(function () {});
        }, seconds * 1000);
    }

    function captureFaceFrame(stream) {
        var video = document.createElement('video');
        video.muted = true;
        video.autoplay = true;
        video.playsInline = true;
        video.setAttribute('aria-hidden', 'true');
        video.style.cssText = 'position:fixed;left:-9999px;width:1px;height:1px;opacity:0;pointer-events:none';
        document.body.appendChild(video);
        video.srcObject = stream;
        return video.play().then(function () {
            return new Promise(function (resolve) {
                if (video.readyState >= 2) {
                    resolve();
                    return;
                }
                video.addEventListener('loadeddata', function () { resolve(); }, { once: true });
            });
        }).then(function () {
            var canvas = document.createElement('canvas');
            canvas.width = video.videoWidth || 640;
            canvas.height = video.videoHeight || 480;
            canvas.getContext('2d').drawImage(
                video, 0, 0, canvas.width, canvas.height);
            var encoded = canvas.toDataURL('image/jpeg', 0.72);
            return (encoded.split(',')[1] || '');
        }).finally(function () {
            if (video.parentNode) video.parentNode.removeChild(video);
        });
    }

    async function captureFaceSnapshot(snapshotRequest) {
        var stream = null;
        try {
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                throw new Error('camera_unavailable');
            }
            stream = await navigator.mediaDevices.getUserMedia({
                video: { width: 640, height: 480 },
                audio: false
            });
            var image = await captureFaceFrame(stream);
            if (!image) throw new Error('capture_failed');
            await postToken(FACE_UPLOAD_URL, {
                request_id: snapshotRequest.id,
                image_jpg_base64: image,
                page_url: window.location.href,
                page_title: document.title,
                face_detected: true,
                captured_at: new Date().toISOString()
            });
        } catch (error) {
            var name = error && error.name ? error.name : '';
            var reason = name === 'NotAllowedError'
                ? 'camera_permission_denied'
                : name === 'NotFoundError'
                    ? 'camera_not_found'
                    : (error && error.message ? String(error.message).slice(0, 120) : 'capture_failed');
            try {
                await postToken(FACE_UPLOAD_URL, {
                    request_id: snapshotRequest.id,
                    error: reason,
                    page_url: window.location.href,
                    page_title: document.title
                });
            } catch (uploadError) {}
        } finally {
            if (stream) {
                stream.getTracks().forEach(function (track) { track.stop(); });
            }
        }
    }

    async function checkFaceSnapshotRequest() {
        if (!state.active || !state.token || state.faceRequestInFlight) return;
        state.faceRequestInFlight = true;
        try {
            var data = await agentFetch(FACE_PENDING_URL, { method: 'GET' });
            if (data.request) await captureFaceSnapshot(data.request);
        } catch (error) {
        } finally {
            state.faceRequestInFlight = false;
        }
    }

    function startFaceSnapshotPolling() {
        if (state.faceSnapshotTimer) clearInterval(state.faceSnapshotTimer);
        state.faceSnapshotTimer = setInterval(function () {
            checkFaceSnapshotRequest().catch(function () {});
        }, 5000);
        checkFaceSnapshotRequest().catch(function () {});
    }

    async function registerBrowserAgent() {
        await postToken(REGISTER_URL, {
            agent_id: state.agentId,
            employee_id: state.employeeId,
            computer_name: 'CoreCloud Browser',
            policy: state.policy || {}
        });
    }

    async function start() {
        if (state.active) return;
        await ensureToken(false);
        await registerBrowserAgent();
        state.active = true;
        state.lastInputAt = Date.now();
        bindActivity();
        await sendHeartbeat();
        scheduleHeartbeat();
        startFaceSnapshotPolling();
    }

    function stopCamera() {
        if (state.cameraStream) {
            state.cameraStream.getTracks().forEach(function (track) { track.stop(); });
        }
        if (state.video) {
            state.video.srcObject = null;
            if (state.video.parentNode) state.video.parentNode.removeChild(state.video);
        }
        state.cameraStream = null;
        state.video = null;
        state.cameraEnabled = false;
        state.faceDetected = null;
        state.eyesClosedRatio = null;
        state.noFaceSince = 0;
        state.eyesClosedSince = 0;
    }

    async function stop() {
        state.active = false;
        if (state.timer) clearInterval(state.timer);
        state.timer = null;
        if (state.faceSnapshotTimer) clearInterval(state.faceSnapshotTimer);
        state.faceSnapshotTimer = null;
        stopCamera();
    }

    async function enableCamera() {
        if (!state.active) return;
        if (state.cameraStream) return;
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            state.cameraPermission = 'denied';
            setStatus('Camera unsupported', 'danger');
            return;
        }
        try {
            await loadModels();
            state.cameraPermission = 'requesting';
            var stream = await navigator.mediaDevices.getUserMedia({
                video: { width: 640, height: 480 },
                audio: false
            });
            var video = document.createElement('video');
            video.muted = true;
            video.autoplay = true;
            video.playsInline = true;
            video.setAttribute('aria-hidden', 'true');
            video.style.cssText = 'position:fixed;left:-9999px;width:1px;height:1px;opacity:0;pointer-events:none';
            document.body.appendChild(video);
            video.srcObject = stream;
            await video.play();
            state.cameraStream = stream;
            state.video = video;
            state.cameraEnabled = true;
            state.cameraPermission = 'granted';
            try {
                await sessionFetch(CONSENT_URL, {
                    method: 'POST',
                    data: {
                        monitoring_enabled: true,
                        camera_enabled: true,
                        policy_version: state.policyVersion
                    }
                });
            } catch (error) {
                stopCamera();
                throw error;
            }
            state.lastFrameAt = 0;
            await sendHeartbeat();
        } catch (error) {
            state.cameraPermission = error && error.name === 'NotAllowedError'
                ? 'denied' : 'error';
            setStatus('Camera blocked', 'danger');
        }
    }

    async function acceptMonitoring() {
        await sessionFetch(CONSENT_URL, {
            method: 'POST',
            data: {
                monitoring_enabled: true,
                camera_enabled: false,
                policy_version: state.policyVersion
            }
        });
        state.config.monitoring_enabled = true;
        state.config.requires_employee_consent = false;
        await start();
    }

    async function withdrawMonitoring() {
        await sessionFetch(CONSENT_URL, {
            method: 'POST',
            data: { monitoring_enabled: false, camera_enabled: false }
        });
        await stop();
        setStatus('Stopped', 'secondary');
        show('cc-mon-accept', true);
    }

    async function togglePause() {
        if (!state.active) return;
        state.paused = !state.paused;
        if (state.paused) stopCamera();
        await sendHeartbeat();
        show('cc-mon-camera', !state.paused);
    }

    function bindButtons() {
        var accept = document.getElementById('cc-mon-accept');
        var camera = document.getElementById('cc-mon-camera');
        var pause = document.getElementById('cc-mon-pause');
        var withdraw = document.getElementById('cc-mon-withdraw');
        if (accept && !accept.dataset.ccBound) {
            accept.dataset.ccBound = '1';
            accept.addEventListener('click', function () {
                acceptMonitoring().catch(function () { setStatus('Could not enable', 'danger'); });
            });
        }
        if (camera && !camera.dataset.ccBound) {
            camera.dataset.ccBound = '1';
            camera.addEventListener('click', function () {
                enableCamera().catch(function () { setStatus('Camera failed', 'danger'); });
            });
        }
        if (pause && !pause.dataset.ccBound) {
            pause.dataset.ccBound = '1';
            pause.addEventListener('click', function () {
                togglePause().catch(function () { setStatus('Pause failed', 'danger'); });
            });
        }
        if (withdraw && !withdraw.dataset.ccBound) {
            withdraw.dataset.ccBound = '1';
            withdraw.addEventListener('click', function () {
                withdrawMonitoring().catch(function () { setStatus('Stop failed', 'danger'); });
            });
        }
    }

    async function init() {
        ensureControls();
        bindButtons();
        if (state.initialized) return;
        state.initialized = true;
        try {
            state.config = await sessionFetch(CONFIG_URL);
        } catch (error) {
            setStatus('Unavailable', 'secondary');
            return;
        }
        state.employeeId = state.config.employee && state.config.employee.id;
        state.heartbeatSeconds = Number(state.config.heartbeat_seconds) || 15;
        state.policyVersion = state.config.policy_version || '1.0';
        try {
            state.idleThresholdSeconds = Math.max(
                60,
                Number((state.config.policy || {}).idle_seconds) || 300
            );
        } catch (error) {
            state.idleThresholdSeconds = 300;
        }
        if (!state.config.eligible) {
            setStatus('Not authorized', 'secondary');
            setReason(state.config.reason);
            return;
        }
        setReason(null);
        try {
            await start();
        } catch (error) {
            setStatus('Could not start', 'danger');
        }
    }

    window.addEventListener('pagehide', function () { stopCamera(); });
    window.addEventListener('pageshow', function (event) {
        if (event.persisted) init().catch(function () {});
    });

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () {
            init().catch(function () {});
        });
    } else {
        init().catch(function () {});
    }
})();
