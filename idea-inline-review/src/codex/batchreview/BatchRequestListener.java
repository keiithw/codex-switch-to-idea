package codex.batchreview;

import com.google.gson.Gson;
import com.intellij.openapi.project.Project;
import com.intellij.openapi.startup.StartupActivity;
import com.intellij.openapi.roots.ProjectFileIndex;
import com.intellij.openapi.vfs.LocalFileSystem;
import com.intellij.openapi.util.Disposer;
import com.intellij.openapi.ui.Messages;
import com.intellij.openapi.application.ApplicationManager;
import java.nio.file.*;
import javax.swing.Timer;

/** Consumes local URI requests for batches belonging to an open project. */
public final class BatchRequestListener implements StartupActivity.DumbAware {
    /** A request contains only the name of an existing local batch. */
    private record Request(String Batch) {}
    /** Baseline metadata binds the request to the repository content root. */
    private record Baseline(String Repository) {}

    @Override public void runActivity(Project project) {
        Path runtime = ReviewBatchAction.runtimeDirectory(System.getenv("LOCALAPPDATA"));
        if (runtime == null) return;
        // Schedule request handling through the IDE event queue for platform model access.
        Path request = runtime.resolve("open-review.json");
        var application = ApplicationManager.getApplication();
        Timer timer = new Timer(1200, event -> {
            if (project.isDisposed() || !Files.isRegularFile(request)) return;
            application.invokeLater(() -> openRequest(project, runtime, request), project.getDisposed());
        });
        Disposer.register(project, timer::stop);
        timer.start();
    }

    private static void openRequest(Project project, Path runtime, Path request) {
        if (!Files.isRegularFile(request)) return;
        try {
            String id = new Gson().fromJson(Files.readString(request), Request.class).Batch();
            if (id == null || !id.matches("[\\p{L}\\p{N}_][\\p{L}\\p{N}_-]{0,63}")) return;
            Path batch = runtime.resolve("review-batches").resolve(id);
            Baseline metadata = new Gson().fromJson(Files.readString(batch.resolve("baseline.json")), Baseline.class);
            var repository = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(Path.of(metadata.Repository()));
            if (repository == null || !ProjectFileIndex.getInstance(project).isInContent(repository)) return;
            // Consume the request before opening the batch, so a second project cannot repeat it.
            Files.delete(request);
            ReviewBatchAction.openBatch(project, batch);
        } catch (Exception failure) {
            try { Files.deleteIfExists(request); } catch (Exception ignored) { }
            Messages.showErrorDialog(project, failure.getMessage(), "Codex Batch Review");
        }
    }
}
