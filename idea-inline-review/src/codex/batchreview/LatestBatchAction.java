package codex.batchreview;

import com.google.gson.Gson;
import com.intellij.openapi.actionSystem.AnActionEvent;
import com.intellij.openapi.project.DumbAwareAction;
import com.intellij.openapi.roots.ProjectFileIndex;
import com.intellij.openapi.ui.Messages;
import com.intellij.openapi.vfs.LocalFileSystem;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Comparator;
import java.util.List;
import java.util.stream.Stream;

/** Opens the newest completed Codex batch belonging to the current IDEA project. */
public final class LatestBatchAction extends DumbAwareAction {
    /** Identifies the repository whose content must belong to the active project. */
    private record Baseline(String Repository) {}

    @Override
    public void actionPerformed(AnActionEvent event) {
        var project = event.getProject();
        if (project == null) return;
        try {
            Path runtime = ReviewBatchAction.runtimeDirectory(System.getenv("LOCALAPPDATA"));
            if (runtime == null) return;
            Path root = runtime.resolve("review-batches");
            if (Files.isDirectory(root)) {
                List<Path> batches;
                try (Stream<Path> entries = Files.list(root)) {
                    batches = entries.filter(path -> Files.isRegularFile(path.resolve("review.json")))
                            .sorted(Comparator.comparingLong((Path path) ->
                                    path.resolve("review.json").toFile().lastModified()).reversed())
                            .toList();
                }
                // Skip other repositories so the shortcut always targets the active project.
                for (Path batch : batches) {
                    Baseline baseline = new Gson().fromJson(
                            Files.readString(batch.resolve("baseline.json")), Baseline.class);
                    var repository = LocalFileSystem.getInstance()
                            .refreshAndFindFileByNioFile(Path.of(baseline.Repository()));
                    if (repository != null && ProjectFileIndex.getInstance(project).isInContent(repository)) {
                        ReviewBatchAction.openBatch(project, batch);
                        return;
                    }
                }
            }
            Messages.showInfoMessage(project, "No completed batch belongs to this project.", "Codex Batch Review");
        } catch (Exception failure) {
            Messages.showErrorDialog(project, failure.getMessage(), "Codex Batch Review");
        }
    }
}
