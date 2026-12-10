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
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import javax.swing.Timer;

/** Consumes local URI requests for batches belonging to an open project. */
public final class BatchRequestListener implements StartupActivity.DumbAware {
    /** A request contains only the name of an existing local batch. */
    private record Request(String Batch) {}
    /** Baseline metadata binds the request to the repository content root. */
    private record Baseline(String Repository) {}

    /** Describes one patch and the repository that owns its active batch. */
    private record Preview(String batch, String repository, List<ReviewBatchAction.PreviewFile> files) {}

    @Override public void runActivity(Project project) {
        Path runtime = ReviewBatchAction.runtimeDirectory(System.getenv("LOCALAPPDATA"));
        if (runtime == null) return;
        // Schedule request handling through the IDE event queue for platform model access.
        Path request = runtime.resolve("open-review.json");
        var application = ApplicationManager.getApplication();
        // Track each file version so projects can share the notice directory without stealing events.
        Map<Path, java.nio.file.attribute.FileTime> seen = new HashMap<>();
        Timer timer = new Timer(750, event -> {
            if (project.isDisposed()) return;
            application.invokeLater(() -> {
                if (Files.isRegularFile(request)) openRequest(project, runtime, request);
                followPreview(project, runtime, seen);
            }, project.getDisposed());
        });
        Disposer.register(project, timer::stop);
        timer.start();
    }

    private static void followPreview(Project project, Path runtime,
                                      Map<Path, java.nio.file.attribute.FileTime> seen) {
        Path notices = runtime.resolve("live-review");
        try {
            ReviewBatchAction.finishPreview(project);
            if (!Files.isDirectory(notices)) return;
            seen.keySet().removeIf(path -> !Files.exists(path));
            var now = java.time.Instant.now();
            Preview latest = null;
            java.nio.file.attribute.FileTime latestTime = null;
            try (var entries = Files.newDirectoryStream(notices, "*.json")) {
                for (Path entry : entries) {
                    var time = Files.getLastModifiedTime(entry);
                    if (time.toInstant().isBefore(now.minusSeconds(120)) || time.equals(seen.put(entry, time))) continue;
                    Preview candidate = new Gson().fromJson(Files.readString(entry), Preview.class);
                    if (candidate == null || candidate.batch() == null || candidate.repository() == null
                            || candidate.files() == null || !entry.getFileName().toString().equals(candidate.batch() + ".json")) continue;
                    Path batch = runtime.resolve("review-batches").resolve(candidate.batch());
                    if (!Files.isRegularFile(batch.resolve("baseline.json"))
                            || Files.exists(batch.resolve("branch-conflict.json"))
                            || Files.exists(batch.resolve("no-changes.json"))) continue;
                    Baseline baseline = new Gson().fromJson(Files.readString(batch.resolve("baseline.json")), Baseline.class);
                    Path root = Path.of(candidate.repository()).toAbsolutePath().normalize();
                    if (baseline == null || !root.equals(Path.of(baseline.Repository()).toAbsolutePath().normalize())) continue;
                    var repository = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(root);
                    if (repository == null || !ProjectFileIndex.getInstance(project).isInContent(repository)) continue;
                    if (latestTime == null || time.compareTo(latestTime) > 0) {
                        latest = candidate;
                        latestTime = time;
                    }
                }
            }
            if (latest != null) {
                Path batch = runtime.resolve("review-batches").resolve(latest.batch());
                ReviewBatchAction.openPreview(project, batch, Path.of(latest.repository()), latest.files());
                ReviewBatchAction.finishPreview(project);
            }
        } catch (Exception failure) {
            // A notice must not interrupt the editor or the normal completed batch review.
            com.intellij.openapi.diagnostic.Logger.getInstance(BatchRequestListener.class)
                    .warn("Could not show the Codex patch preview", failure);
        }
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
