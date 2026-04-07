/** @odoo-module **/

import { Component, useState, useRef, onMounted, onPatched, onWillUnmount, markup } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { rpc } from "@web/core/network/rpc";
import { registry } from "@web/core/registry";

// Acciones rápidas que aparecen en la pantalla de bienvenida
const QUICK_ACTIONS = [
    { label: "📊 Ventas del mes",         text: "Muéstrame las ventas del mes actual" },
    { label: "📋 Cotizaciones pendientes", text: "¿Cuáles son mis cotizaciones pendientes?" },
    { label: "📦 Stock crítico",           text: "¿Qué productos tienen stock crítico o en cero?" },
    { label: "💰 Facturas por cobrar",     text: "Muéstrame las facturas pendientes de cobro" },
];

/**
 * Convierte Markdown básico a HTML seguro para renderizar en el chat.
 * Soporta: tablas, negritas, cursivas, listas, encabezados, código, links.
 */
function markdownToHtml(text) {
    if (!text) return "";

    let html = text;

    // Escapar HTML peligroso
    html = html.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

    // Bloques de código (```)
    html = html.replace(/```(\w*)\n([\s\S]*?)```/g, (_match, _lang, code) => {
        return `<pre class="ai-code-block"><code>${code.trim()}</code></pre>`;
    });

    // Código inline (`code`)
    html = html.replace(/`([^`]+)`/g, "<code class='ai-code-inline'>$1</code>");

    // Links [texto](url) — solo se permite http/https para evitar XSS con javascript:
    html = html.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_match, text, url) => {
        const safe = /^https?:\/\//i.test(url.trim());
        if (!safe) return text; // URL no segura → solo el texto
        return `<a href="${url.trim()}" target="_blank" rel="noopener noreferrer">${text}</a>`;
    });

    // Tablas Markdown
    html = html.replace(
        /^(\|.+\|)\n(\|[\s\-:|]+\|)\n((?:\|.+\|\n?)*)/gm,
        (_match, headerRow, _separatorRow, bodyRows) => {
            const headers = headerRow.split("|").filter((c) => c.trim());
            let table = '<table class="ai-table"><thead><tr>';
            for (const h of headers) {
                table += `<th>${h.trim()}</th>`;
            }
            table += "</tr></thead><tbody>";

            const rows = bodyRows.trim().split("\n");
            for (const row of rows) {
                const cells = row.split("|").filter((c) => c.trim());
                table += "<tr>";
                for (const cell of cells) {
                    table += `<td>${cell.trim()}</td>`;
                }
                table += "</tr>";
            }
            table += "</tbody></table>";
            return table;
        }
    );

    // Encabezados
    html = html.replace(/^### (.+)$/gm, "<h4>$1</h4>");
    html = html.replace(/^## (.+)$/gm, "<h3>$1</h3>");
    html = html.replace(/^# (.+)$/gm, "<h3>$1</h3>");

    // Negritas y cursivas
    html = html.replace(/\*\*\*(.+?)\*\*\*/g, "<strong><em>$1</em></strong>");
    html = html.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    html = html.replace(/\*(.+?)\*/g, "<em>$1</em>");

    // Listas no ordenadas
    html = html.replace(/^[\-\*] (.+)$/gm, "<li>$1</li>");
    html = html.replace(/((?:<li>.*<\/li>\n?)+)/g, "<ul>$1</ul>");

    // Listas ordenadas
    html = html.replace(/^\d+\. (.+)$/gm, "<li>$1</li>");

    // Saltos de línea (doble enter = párrafo, simple = <br>)
    html = html.replace(/\n\n/g, "</p><p>");
    html = html.replace(/\n/g, "<br>");

    // Limpiar <br> dentro de tablas y listas
    html = html.replace(/<\/table><br>/g, "</table>");
    html = html.replace(/<\/ul><br>/g, "</ul>");
    html = html.replace(/<\/pre><br>/g, "</pre>");

    return `<p>${html}</p>`;
}

/** Devuelve HH:MM de la hora actual */
function nowTime() {
    return new Date().toLocaleTimeString("es-PE", { hour: "2-digit", minute: "2-digit" });
}

/** Convierte un timestamp ISO UTC (ej: "2026-03-26T14:30:00Z") a HH:MM local.
 *  Si ya es HH:MM, lo devuelve tal cual. */
function isoToLocalTime(ts) {
    if (!ts) return null;
    if (/^\d{2}:\d{2}$/.test(ts)) return ts; // ya es HH:MM
    try {
        return new Date(ts).toLocaleTimeString("es-PE", { hour: "2-digit", minute: "2-digit" });
    } catch {
        return ts;
    }
}

export class AiChatPanel extends Component {
    static template = "ai_agent_bridge.AiChatPanel";
    static props = {};

    setup() {
        try {
            this.user = useService("user");
        } catch {
            this.user = { name: "Usuario" };
        }

        this.companyService = null;
        try {
            this.companyService = useService("company");
        } catch {
            console.warn("Company service not available");
        }

        this.busService = null;
        try {
            this.busService = useService("bus_service");
        } catch {
            console.warn("Bus service not available");
        }

        this.state = useState({
            isOpen: false,
            isLoading: false,
            isRecording: false,
            messages: [],
            attachedFile: null,
            notifCount: 0,      // badge de notificación
            copiedIdx: null,    // índice del mensaje copiado (feedback visual)
        });

        this.quickActions = QUICK_ACTIONS;

        this.messagesContainer = useRef("messagesContainer");
        this.inputField = useRef("inputField");
        this.fileInput = useRef("fileInput");

        this._mediaRecorder = null;
        this._audioChunks = [];
        this._audioUrls = [];
        this._cancellingRecording = false;
        this._historyLoaded = false;
        this._busCleanups = [];
        this._copiedTimer = null;
        this._processingTimeouts = new Map();

        onMounted(async () => {
            await this._loadHistory();
            this._subscribeToNotifications();
        });

        onPatched(() => {
            this._scrollToBottom();
        });

        onWillUnmount(() => {
            this._unsubscribeFromNotifications();
            if (this._mediaRecorder && this._mediaRecorder.state === "recording") {
                this._mediaRecorder.stop();
            }
            for (const url of this._audioUrls) {
                try { URL.revokeObjectURL(url); } catch (_) {}
            }
            this._audioUrls = [];
            if (this._copiedTimer) clearTimeout(this._copiedTimer);
            for (const t of this._processingTimeouts.values()) clearTimeout(t);
            this._processingTimeouts.clear();
        });
    }

    _startProcessingTimeout(jobId, msgRef) {
        const TIMEOUT_MS = 90_000;
        const t = setTimeout(() => {
            if (msgRef && msgRef.isProcessing) {
                msgRef.content = "No se recibió respuesta. El servidor puede estar ocupado. Intenta de nuevo.";
                msgRef.isProcessing = false;
                this._saveToSessionStorage();
            }
            this._processingTimeouts.delete(jobId);
        }, TIMEOUT_MS);
        this._processingTimeouts.set(jobId, t);
    }

    _clearProcessingTimeout(jobId) {
        const t = this._processingTimeouts.get(jobId);
        if (t) {
            clearTimeout(t);
            this._processingTimeouts.delete(jobId);
        }
    }

    get userName() {
        return this.user.name || "Usuario";
    }

    togglePanel() {
        this.state.isOpen = !this.state.isOpen;
        if (this.state.isOpen) {
            this.state.notifCount = 0;
        }
    }

    onKeyDown(ev) {
        if (ev.key === "Enter" && !ev.shiftKey) {
            ev.preventDefault();
            this.sendMessage();
        }
    }

    /** Auto-resize del textarea al escribir */
    onTextareaInput(ev) {
        const el = ev.target;
        el.style.height = "auto";
        el.style.height = Math.min(el.scrollHeight, 120) + "px";
    }

    renderMarkdown(text) {
        return markup(markdownToHtml(text));
    }

    // ------------------------------------------------------------------
    // Acciones rápidas
    // ------------------------------------------------------------------

    sendQuickAction(text) {
        this.sendMessage(text);
    }

    // ------------------------------------------------------------------
    // Copiar mensaje
    // ------------------------------------------------------------------

    async copyMessage(msgIdx, content) {
        try {
            // Quitar markdown básico para copiar texto plano
            const plain = content
                .replace(/\*\*\*(.+?)\*\*\*/g, "$1")
                .replace(/\*\*(.+?)\*\*/g, "$1")
                .replace(/\*(.+?)\*/g, "$1")
                .replace(/^#{1,4} /gm, "")
                .replace(/`([^`]+)`/g, "$1")
                .replace(/```[\s\S]*?```/g, "");
            await navigator.clipboard.writeText(plain);
            this.state.copiedIdx = msgIdx;
            if (this._copiedTimer) clearTimeout(this._copiedTimer);
            this._copiedTimer = setTimeout(() => {
                this.state.copiedIdx = null;
            }, 2000);
        } catch {
            // Fallback si no hay permiso de clipboard
        }
    }

    // ------------------------------------------------------------------
    // Feedback 👍 / 👎
    // ------------------------------------------------------------------

    _getFeedbackKey() {
        try {
            const uid = this.user && this.user.userId;
            return uid ? `ai_chat_feedback_${uid}` : "ai_chat_feedback";
        } catch {
            return "ai_chat_feedback";
        }
    }

    _loadFeedbackMap() {
        try {
            const raw = localStorage.getItem(this._getFeedbackKey());
            if (raw) return JSON.parse(raw) || {};
        } catch { /* ignorar */ }
        return {};
    }

    _saveFeedbackMap(map) {
        try {
            // Limitar a los últimos 100 entries para evitar crecimiento ilimitado
            const entries = Object.entries(map);
            const trimmed = entries.length > 100
                ? Object.fromEntries(entries.slice(-100))
                : map;
            localStorage.setItem(this._getFeedbackKey(), JSON.stringify(trimmed));
        } catch (e) {
            console.warn("[AiChat] Error guardando feedback map:", e);
        }
    }

    _applyFeedbackMap() {
        // El feedback del servidor (ya incluido en msg.feedback) tiene precedencia.
        // Solo aplicar el mapa local para mensajes que aún no tienen feedback del servidor.
        const map = this._loadFeedbackMap();
        for (const msg of this.state.messages) {
            if (msg.log_id && !msg.feedback) {
                msg.feedback = map[msg.log_id] || null;
            }
        }
    }

    async setFeedback(msgIdx, value) {
        const msg = this.state.messages[msgIdx];
        if (!msg) return;

        // Toggle: si ya tiene el mismo valor, lo quita
        const newValue = msg.feedback === value ? null : value;
        msg.feedback = newValue;

        // Persistir en localStorage (persiste entre sesiones del navegador)
        if (msg.log_id) {
            const map = this._loadFeedbackMap();
            if (newValue === null) {
                delete map[msg.log_id];
            } else {
                map[msg.log_id] = newValue;
            }
            this._saveFeedbackMap(map);

            // Enviar al backend
            try {
                await rpc("/web/ai_agent/feedback", { log_id: msg.log_id, value: newValue });
            } catch (e) {
                console.warn("[AiChat] Error guardando calificación:", e);
            }
        }
    }

    // ------------------------------------------------------------------
    // Envío de mensajes
    // ------------------------------------------------------------------

    async sendMessage(textOverride) {
        const input = this.inputField.el;
        const message = textOverride || (input?.value || "").trim();
        const hasAttachment = !!this.state.attachedFile;

        if ((!message && !hasAttachment) || this.state.isLoading) return;

        if (input) {
            input.value = "";
            input.style.height = "auto";
        }

        const attachment = this.state.attachedFile;
        this.state.attachedFile = null;

        const userContent = message && attachment
            ? `${message}\n📎 ${attachment.name}`
            : message || `📎 ${attachment?.name}`;

        this.state.messages.push({
            role: "user",
            content: userContent,
            timestamp: nowTime(),
        });

        const processingMsg = {
            role: "assistant",
            content: "⏳ Procesando...",
            isProcessing: true,
            jobId: null,
            timestamp: nowTime(),
        };
        this.state.messages.push(processingMsg);
        this.state.isLoading = true;

        this._saveToSessionStorage();

        const contextRecord = this._getCurrentRecordContext();
        const payload = { message, context_record: contextRecord };
        if (attachment) payload.attachment = attachment;

        // Enviar empresa activa explícitamente para garantizar contexto correcto
        // en entornos multi-empresa donde el orden de allowed_company_ids puede variar
        if (this.companyService) {
            try {
                payload.active_company_id = this.companyService.currentCompany.id;
                payload.allowed_company_ids = this.companyService.allowedCompanyIds;
            } catch (_e) { /* servicio no disponible, el controller usará la sesión */ }
        }

        try {
            const result = await rpc("/web/ai_agent/chat", payload);

            if (result.status === "processing" && result.job_id) {
                processingMsg.jobId = result.job_id;
                this._startProcessingTimeout(result.job_id, processingMsg);
                this.state.isLoading = false;
            } else if (result.reply) {
                processingMsg.content = result.reply;
                processingMsg.isProcessing = false;
                if (result.attachments && result.attachments.length > 0) {
                    processingMsg.attachments = result.attachments;
                }
                this.state.isLoading = false;
            } else {
                processingMsg.content = "No se recibió respuesta del agente.";
                processingMsg.isProcessing = false;
                this.state.isLoading = false;
            }
        } catch (error) {
            processingMsg.content = "Hubo un error al conectar con el asistente. Intenta de nuevo.";
            processingMsg.isProcessing = false;
            this.state.isLoading = false;
        }
    }

    async sendAudioMessage(audioBase64, audioUrl) {
        this.state.isLoading = true;

        const attachment = this.state.attachedFile;
        this.state.attachedFile = null;

        const msgIndex = this.state.messages.length;
        this.state.messages.push({
            role: "user",
            content: attachment ? `📎 ${attachment.name}` : "",
            audioUrl: audioUrl,
            isVoiceMessage: true,
            transcription: null,
            timestamp: nowTime(),
        });

        this._saveToSessionStorage();

        const contextRecord = this._getCurrentRecordContext();

        try {
            const payload = {
                message: "",
                audio_data: audioBase64,
                context_record: contextRecord,
            };
            if (attachment) payload.attachment = attachment;

            const result = await rpc("/web/ai_agent/chat", payload);

            if (result.transcription) {
                this.state.messages[msgIndex].transcription = result.transcription;
                this.state.messages[msgIndex].content = result.transcription;
            }
            if (result.audio_attachment_url) {
                this.state.messages[msgIndex].audioUrl = result.audio_attachment_url;
            }

            if (result.status === "processing" && result.job_id) {
                const voiceProcessingMsg = {
                    role: "assistant",
                    content: "⏳ Procesando...",
                    isProcessing: true,
                    jobId: result.job_id,
                    timestamp: nowTime(),
                };
                this.state.messages.push(voiceProcessingMsg);
                this._startProcessingTimeout(result.job_id, voiceProcessingMsg);
                this.state.isLoading = false;
            } else if (result.reply) {
                this.state.messages.push({
                    role: "assistant",
                    content: result.reply,
                    attachments: result.attachments || [],
                    timestamp: nowTime(),
                });
                this.state.isLoading = false;
            } else {
                this.state.messages.push({
                    role: "assistant",
                    content: result.status === "error" ? result.reply || "Error del agente." : "",
                    timestamp: nowTime(),
                });
                this.state.isLoading = false;
            }

            this._saveToSessionStorage();
        } catch (error) {
            this.state.messages.push({
                role: "assistant",
                content: "Hubo un error al procesar el audio. Intenta de nuevo.",
                timestamp: nowTime(),
            });
            this.state.isLoading = false;
            this._saveToSessionStorage();
        }
    }

    // ------------------------------------------------------------------
    // Pilar 5 — Adjuntos multimodales
    // ------------------------------------------------------------------

    triggerFileInput() {
        this.fileInput.el?.click();
    }

    async handleFileSelect(event) {
        const file = event.target.files?.[0];
        if (!file) return;

        const allowedTypes = ["application/pdf", "image/jpeg", "image/jpg", "image/png"];
        if (!allowedTypes.includes(file.type)) {
            alert("Solo se permiten archivos PDF, JPG o PNG.");
            event.target.value = "";
            return;
        }

        const MAX_SIZE_MB = 10;
        if (file.size > MAX_SIZE_MB * 1024 * 1024) {
            alert(`El archivo no debe superar ${MAX_SIZE_MB} MB.`);
            event.target.value = "";
            return;
        }

        const reader = new FileReader();
        reader.readAsDataURL(file);
        reader.onloadend = () => {
            if (!this.__owl__) return;
            const parts = reader.result.split(",");
            if (parts.length !== 2 || !parts[1]) {
                alert("Error al leer el archivo. Intenta de nuevo.");
                return;
            }
            this.state.attachedFile = {
                name: file.name,
                data_b64: parts[1],
                mime_type: file.type,
            };
        };
        event.target.value = "";
    }

    removeAttachment() {
        this.state.attachedFile = null;
    }

    // ------------------------------------------------------------------
    // Audio
    // ------------------------------------------------------------------

    async toggleRecording() {
        if (this.state.isRecording) {
            this._stopRecording();
        } else {
            await this._startRecording();
        }
    }

    async _startRecording() {
        try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            this._audioChunks = [];

            let recorderOptions = {};
            if (MediaRecorder.isTypeSupported("audio/webm;codecs=opus")) {
                recorderOptions = { mimeType: "audio/webm;codecs=opus" };
            } else if (MediaRecorder.isTypeSupported("audio/webm")) {
                recorderOptions = { mimeType: "audio/webm" };
            }

            this._mediaRecorder = new MediaRecorder(stream, recorderOptions);

            this._mediaRecorder.ondataavailable = (event) => {
                if (event.data && event.data.size > 0) {
                    this._audioChunks.push(event.data);
                }
            };

            this._mediaRecorder.onstop = async () => {
                stream.getTracks().forEach((track) => track.stop());

                if (this._cancellingRecording) {
                    this._cancellingRecording = false;
                    this._audioChunks = [];
                    return;
                }

                if (this._audioChunks.length === 0) {
                    if (this.__owl__) {
                        this.state.messages.push({
                            role: "assistant",
                            content: "No se capturó audio. La grabación fue demasiado corta o el micrófono no tiene permisos.",
                            timestamp: nowTime(),
                        });
                        this.state.isLoading = false;
                    }
                    return;
                }

                const mimeType = this._mediaRecorder.mimeType || "audio/webm";
                const audioBlob = new Blob(this._audioChunks, { type: mimeType });

                if (audioBlob.size < 1000) {
                    if (this.__owl__) {
                        this.state.messages.push({
                            role: "assistant",
                            content: "La grabación fue demasiado corta. Mantén presionado el botón mientras hablas.",
                            timestamp: nowTime(),
                        });
                        this.state.isLoading = false;
                    }
                    return;
                }

                const audioUrl = URL.createObjectURL(audioBlob);
                this._audioUrls.push(audioUrl);

                const reader = new FileReader();
                reader.readAsDataURL(audioBlob);
                reader.onloadend = async () => {
                    if (!this.__owl__) return;

                    const dataUrl = reader.result;
                    const parts = dataUrl.split(",");
                    if (parts.length !== 2 || !parts[1]) {
                        this.state.messages.push({
                            role: "assistant",
                            content: "Error al procesar el audio. Intenta de nuevo.",
                            timestamp: nowTime(),
                        });
                        this.state.isLoading = false;
                        return;
                    }

                    const base64 = parts[1];
                    await this.sendAudioMessage(base64, audioUrl);
                };
            };

            this._mediaRecorder.start(200);
            this.state.isRecording = true;
        } catch (error) {
            console.error("Error accessing microphone:", error);
            this.state.messages.push({
                role: "assistant",
                content: "No se pudo acceder al micrófono. Verifica los permisos del navegador.",
                timestamp: nowTime(),
            });
        }
    }

    _stopRecording() {
        if (this._mediaRecorder && this._mediaRecorder.state === "recording") {
            this._mediaRecorder.stop();
        }
        this.state.isRecording = false;
    }

    cancelRecording() {
        this._cancellingRecording = true;
        this._stopRecording();
    }

    // ------------------------------------------------------------------
    // SessionStorage
    // ------------------------------------------------------------------

    _getStorageKey() {
        try {
            const uid = this.user && this.user.userId;
            return uid ? `ai_chat_history_${uid}` : "ai_chat_history";
        } catch {
            return "ai_chat_history";
        }
    }

    _saveToSessionStorage() {
        try {
            const clean = this.state.messages
                .filter((m) => !m.isProcessing)
                .map((m) => {
                    const copy = { ...m };
                    if (copy.audioUrl && copy.audioUrl.startsWith("blob:")) {
                        delete copy.audioUrl;
                    }
                    return copy;
                });
            if (clean.length > 0) {
                sessionStorage.setItem(this._getStorageKey(), JSON.stringify(clean));
            }
        } catch (e) {
            console.warn("Error saving to sessionStorage:", e);
        }
    }

    async clearHistory() {
        if (this.state.messages.length > 0) {
            const confirmed = window.confirm("¿Iniciar una nueva conversación? Se borrará el historial actual.");
            if (!confirmed) return;
        }
        try {
            await rpc("/web/ai_agent/session/invalidate", {});
        } catch {
            // No es crítico si falla
        }
        this.state.messages = [];
        try {
            sessionStorage.removeItem(this._getStorageKey());
        } catch {
            // Ignorar errores
        }
    }

    async _loadHistory() {
        if (this._historyLoaded) return;
        this._historyLoaded = true;

        let serverMessages = [];
        try {
            const result = await rpc("/web/ai_agent/history", {});
            serverMessages = Array.isArray(result.messages) ? result.messages.map((m) => {
                const mapped = { ...m };
                if (m.audioAttachmentUrl && !m.audioUrl) {
                    mapped.audioUrl = m.audioAttachmentUrl;
                }
                // Convertir timestamp ISO UTC a HH:MM local para mostrar
                if (m.timestamp_utc) {
                    mapped.timestamp = isoToLocalTime(m.timestamp_utc);
                }
                return mapped;
            }) : [];
        } catch (error) {
            console.warn("[AiChat] Error RPC /history:", error);
        }

        if (serverMessages.length > 0) {
            // El servidor es la fuente de verdad — feedback y timestamps vienen de la BD
            this.state.messages = serverMessages;
        }

        // El feedback del servidor ya viene en cada mensaje (campo feedback).
        // _applyFeedbackMap solo rellena mensajes que el servidor no enriqueció aún
        // (ej: mensaje recién enviado que aún no pasó por /history).
        this._applyFeedbackMap();
    }

    // ------------------------------------------------------------------
    // Bus subscriptions
    // ------------------------------------------------------------------

    _subscribeToNotifications() {
        if (!this.busService) return;

        try {
            const cleanupChat = this.busService.subscribe("ai_agent/chat_result", (payload) => {
                this._handleAgentResult(payload);
            });
            if (typeof cleanupChat === "function") this._busCleanups.push(cleanupChat);

            const cleanupTask = this.busService.subscribe("ai_agent/scheduled_task_result", (payload) => {
                this._handleScheduledTaskResult(payload);
            });
            if (typeof cleanupTask === "function") this._busCleanups.push(cleanupTask);
        } catch (error) {
            console.warn("Error subscribing to bus notifications:", error);
        }
    }

    _unsubscribeFromNotifications() {
        for (const cleanup of this._busCleanups) {
            try { cleanup(); } catch (e) { console.warn("Error unsubscribing from bus:", e); }
        }
        this._busCleanups = [];
    }

    _handleAgentResult(payload) {
        if (!payload || !payload.job_id) return;

        const msgIdx = this.state.messages.findIndex(
            (m) => m.isProcessing && m.jobId === payload.job_id
        );

        const isProactive = payload.type === "proactive_alert";

        this._clearProcessingTimeout(payload.job_id);

        if (msgIdx === -1) {
            this.state.messages.push({
                role: "assistant",
                content: payload.reply || "",
                attachments: payload.attachments || [],
                isProactiveAlert: isProactive,
                log_id: payload.log_id || null,
                timestamp: nowTime(),
            });
        } else {
            const msg = this.state.messages[msgIdx];
            msg.content = payload.reply || "";
            msg.isProcessing = false;
            msg.jobId = null;
            msg.isProactiveAlert = isProactive;
            msg.log_id = payload.log_id || null;
            if (payload.attachments && payload.attachments.length > 0) {
                msg.attachments = payload.attachments;
            }
            if (payload.user_attachment && msgIdx > 0) {
                const userMsg = this.state.messages[msgIdx - 1];
                if (userMsg && userMsg.role === "user") {
                    userMsg.attachments = [payload.user_attachment];
                }
            }
        }

        this._saveToSessionStorage();

        if (!this.state.isOpen) {
            this.state.notifCount += 1;
            this.state.isOpen = true;
        }
    }

    async _handleScheduledTaskResult(message) {
        try {
            const result = await rpc("/web/ai_agent/history", {});
            if (result.messages && result.messages.length > 0) {
                this.state.messages = result.messages;
            }
        } catch (error) {
            console.warn("Error reloading history after scheduled task:", error);
        }

        if (!this.state.isOpen && message.status === "success") {
            this.state.isOpen = true;
        }

        if (message.status === "success") {
            this.state.notifCount += 1;
        }
    }

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------

    _getCurrentRecordContext() {
        try {
            const url = new URL(window.location.href);
            const model = url.searchParams.get("model");
            const id = url.searchParams.get("id");
            if (model && id) {
                return { model, id: parseInt(id), view: model };
            }
        } catch {
            // No es crítico si falla
        }
        return null;
    }

    _scrollToBottom() {
        const container = this.messagesContainer.el;
        if (container) {
            container.scrollTop = container.scrollHeight;
        }
    }
}

registry.category("main_components").add("AiChatPanel", {
    Component: AiChatPanel,
});
