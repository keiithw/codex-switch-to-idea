package codex.batchreview;

import com.google.gson.Gson;
import com.intellij.openapi.project.Project;
import com.intellij.openapi.startup.StartupActivity;
import com.intellij.openapi.roots.ProjectFileIndex;
import com.intellij.openapi.vfs.LocalFileSystem;
import com.intellij.openapi.util.Disposer;
import com.intellij.openapi.ui.Messages;
import com.intellij.openapi.application.WriteIntentReadAction;
import java.nio.file.*;
import javax.swing.Timer;

/** Consumes local URI requests for batches belonging to an open project. */
public final class BatchRequestListener implements StartupActivity.DumbAware {
    /** A request contains only the name of an existing local batch. */
    private record Request(String Batch) {}
    /** Baseline metadata binds the request to the repository content root. */
    private record Baseline(String Repository) {}

    @Override public void runActivity(Project project) {
        // Bind the requested chord in the active user keymap, including custom keymap copies.
        com.intellij.openapi.application.ApplicationManager.getApplication().invokeLater(() -> {
            if (project.isDisposed()) return;
            var keymap = com.intellij.openapi.keymap.KeymapManager.getInstance().getActiveKeymap();
            var shortcut = com.intellij.openapi.actionSystem.KeyboardShortcut.fromString("alt shift R");
            String action = "Codex.Batch.LatestInlineReview";
            var logger = com.intellij.openapi.diagnostic.Logger.getInstance(BatchRequestListener.class);
            for (String conflict : keymap.getActionIds(shortcut)) {
                if (!action.equals(conflict)) {
                    logger.info("Reassigning Alt+Shift+R from " + conflict + " to " + action);
                    keymap.removeShortcut(conflict, shortcut);
                }
            }
            if (!java.util.Arrays.asList(keymap.getShortcuts(action)).contains(shortcut)) {
                keymap.addShortcut(action, shortcut);
            }
            logger.info("Codex review shortcut registered in " + keymap.getName()
                    + ": " + java.util.Arrays.toString(keymap.getActionIds(shortcut)));
        });
        Path root = Path.of(System.getenv("LOCALAPPDATA"), "CodexSwitch2IDEA");
        // Swing timers do not acquire the platform model lock automatically.
        Timer timer = new Timer(1200, event -> WriteIntentReadAction.run((Runnable) () -> {
            Path request = root.resolve("open-review.json");
            if (!Files.isRegularFile(request) || project.isDisposed()) return;
            try {
                String id = new Gson().fromJson(Files.readString(request), Request.class).Batch();
                if (id == null || !id.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,63}")) return;
                Path batch = root.resolve("review-batches").resolve(id);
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
        }));
        Disposer.register(project, () -> timer.stop());
        timer.start();
    }
}
