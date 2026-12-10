package codex.batchreview;

import com.intellij.ide.ApplicationInitializedListener;
import com.intellij.openapi.Disposable;
import com.intellij.openapi.application.ApplicationManager;
import com.intellij.openapi.diagnostic.Logger;
import kotlin.Unit;
import kotlin.coroutines.Continuation;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.stream.Stream;

/** Ties the Windows O/D listener started by this IDE to the application lifetime. */
public final class CodexListenerLifecycleService implements Disposable {
    /** Reports startup failures in the IDEA log. */
    private static final Logger LOG = Logger.getInstance(CodexListenerLifecycleService.class);

    /** Child process owned by this IDEA instance. */
    private Process ownedProcess;

    /** Starts the installed companion after application initialization, including the welcome screen. */
    public static final class Startup implements ApplicationInitializedListener {
        @Override
        public Object execute(Continuation<? super Unit> continuation) {
            // Resolve the same installed runtime used by the review actions.
            Path runtime = ReviewBatchAction.runtimeDirectory(System.getenv("LOCALAPPDATA"));
            if (runtime != null) {
                ApplicationManager.getApplication().getService(CodexListenerLifecycleService.class)
                        .startIfAvailable(runtime);
            }
            return Unit.INSTANCE;
        }
    }

    /** Starts the installed companion once for this IDEA application. */
    synchronized void startIfAvailable(Path runtime) {
        // Reuse the login listener when it already owns the global hotkeys.
        String systemRoot = System.getenv("SystemRoot");
        if (File.separatorChar != '\\' || systemRoot == null || ownedProcess != null && ownedProcess.isAlive()) return;
        Path script = runtime.resolve("Switch-CodexToIdea.ps1");
        if (!Files.isRegularFile(script) || isListenerRunning(script)) return;

        // Start the installed script with the same Windows PowerShell and STA mode as login startup.
        Path powershell = Path.of(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
        try {
            ownedProcess = new ProcessBuilder(powershell.toString(), "-NoProfile", "-STA",
                    "-WindowStyle", "Hidden", "-File", script.toString())
                    .directory(runtime.toFile())
                    .redirectOutput(ProcessBuilder.Redirect.DISCARD)
                    .redirectError(ProcessBuilder.Redirect.DISCARD)
                    .start();
        } catch (IOException failure) {
            LOG.warn("Could not start the Codex O/D listener", failure);
        }
    }

    /** Identifies the installed script launched through PowerShell's file entry point. */
    private static boolean isListenerRunning(Path script) {
        try (Stream<ProcessHandle> processes = ProcessHandle.allProcesses()) {
            return processes.map(ProcessHandle::info).anyMatch(info -> {
                String[] args = info.arguments().orElseGet(() -> new String[0]);
                return args.length > 0 && Arrays.stream(args).anyMatch("-File"::equalsIgnoreCase)
                        && Arrays.stream(args).anyMatch(script.toString()::equalsIgnoreCase);
            });
        }
    }

    /** Stops the companion process owned by this IDEA instance during disposal. */
    @Override
    public synchronized void dispose() {
        // Process ownership is recorded at launch and remains scoped to this application.
        if (ownedProcess != null && ownedProcess.isAlive()) ownedProcess.destroy();
    }
}
