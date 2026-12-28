// Run via node --input-type=module -e from the installed Pi package. Use the same
// SDK and credential format as the RPC process. Only the device prompt crosses stdout.
import { join } from "node:path";
import { ModelRuntime } from "@earendil-works/pi-coding-agent";

process.umask(0o077);
const runtime = await ModelRuntime.create({
    authPath: join(process.env.PI_CODING_AGENT_DIR, "auth.json"),
    modelsPath: null,
    refreshOnCreate: false,
});
try {
    await runtime.login("openai-codex", "oauth", {
        signal: AbortSignal.timeout(16 * 60_000),
        prompt: async () => "device_code",
        notify(event) {
            if (event.type === "device_code") {
                console.log(JSON.stringify({
                    user_code: event.userCode,
                    verification_uri: event.verificationUri,
                    expires_in: event.expiresInSeconds,
                }));
            }
        },
    });
} catch {
    // Provider errors can contain credentials. The parent handles timeout and failure.
    process.exitCode = 1;
} finally {
    await runtime.dispose();
}
