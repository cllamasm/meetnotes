# Vexa Lite + aws CLI + fixes for Vexa bugs. Used by compose.local.yml.
# Each patch fails the build if upstream code changes.
ARG VEXA_LITE_VERSION=v0.12.29
FROM vexaai/vexa-lite:${VEXA_LITE_VERSION}

# aws CLI: the signed-in bot stores its Google session in MinIO with it.
RUN python3 -m venv /opt/venvs/awscli \
    && /opt/venvs/awscli/bin/pip install --no-cache-dir awscli \
    && ln -s /opt/venvs/awscli/bin/aws /usr/local/bin/aws \
    && aws --version

# Fix: --incognito makes the signed-in bot ignore its Google profile.
ARG CAPTURE_BRIDGE=/app/core/meetings/services/bot/dist/capture-bridge.js
RUN grep -q 'const args = \[...getAuthenticatedBrowserArgs(), ...getJoinBrowserArgs()\];' "$CAPTURE_BRIDGE" \
    && sed -i 's/const args = \[...getAuthenticatedBrowserArgs(), ...getJoinBrowserArgs()\];/const args = [...getAuthenticatedBrowserArgs(), ...getJoinBrowserArgs().filter((a) => a !== "--incognito")];/' "$CAPTURE_BRIDGE" \
    && grep -q 'getJoinBrowserArgs().filter((a) => a !== "--incognito")' "$CAPTURE_BRIDGE"

# Fix: preflight check ignores TRANSCRIPTION_MODEL and sends "whisper-1" (Groq: 404).
RUN files="$(grep -rl --include=config_preflight.py 'audio_probe_body(spec.get("payload_model") or "whisper-1")' /app /opt)" \
    && [ -n "$files" ] \
    && for f in $files; do \
         sed -i 's/audio_probe_body(spec.get("payload_model") or "whisper-1")/audio_probe_body(spec.get("payload_model") or (env.get("TRANSCRIPTION_MODEL") or "").strip() or "whisper-1")/' "$f"; \
       done \
    && ! grep -rl --include=config_preflight.py 'audio_probe_body(spec.get("payload_model") or "whisper-1")' /app /opt

# Fix: field must be "timestamp_granularities[]" (Groq: 400, no transcript).
ARG TRANSCRIPTION_CLIENT=/app/core/meetings/modules/whisper/dist/transcription-client.js
RUN grep -q 'name="timestamp_granularities"' "$TRANSCRIPTION_CLIENT" \
    && sed -i 's/name="timestamp_granularities"/name="timestamp_granularities[]"/' "$TRANSCRIPTION_CLIENT" \
    && grep -q 'name="timestamp_granularities\[\]"' "$TRANSCRIPTION_CLIENT"

# Fix: detect "removed from the meeting", or a kicked bot keeps recording silence.
ARG MEET_SELECTORS=/app/core/meetings/modules/join/dist/googlemeet/selectors.js
RUN grep -q '^exports.googleRemovalIndicators = \[$' "$MEET_SELECTORS" \
    && sed -i '/^exports.googleRemovalIndicators = \[$/a\
    "text=/removed from the (meeting|call)/i",\
    "text=/removed you from/i",\
    "button:has-text(\\"Return to home screen\\")",' "$MEET_SELECTORS" \
    && grep -q 'removed from the (meeting|call)' "$MEET_SELECTORS"
