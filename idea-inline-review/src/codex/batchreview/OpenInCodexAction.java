package codex.batchreview;

import com.intellij.openapi.actionSystem.ActionUpdateThread;
import com.intellij.openapi.actionSystem.AnActionEvent;
import com.intellij.openapi.actionSystem.CommonDataKeys;
import com.intellij.openapi.fileEditor.FileDocumentManager;
import com.intellij.openapi.project.DumbAwareAction;
import com.intellij.openapi.ui.Messages;
import com.intellij.openapi.vfs.VirtualFile;

import java.awt.Desktop;
import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;

/** Opens a new Codex Desktop session from a local IDEA project or editor context. */
public abstract class OpenInCodexAction extends DumbAwareAction {
    /** Indicates whether this action requires a selected local file. */
    private final boolean includeFile;

    private OpenInCodexAction(boolean includeFile) {
        this.includeFile = includeFile;
    }

    /** Opens Codex with a local file reference and the editor's selection or caret line. */
    public static final class File extends OpenInCodexAction {
        public File() {
            super(true);
        }
    }

    /** Opens Codex with the current project directory as its working directory. */
    public static final class Project extends OpenInCodexAction {
        public Project() {
            super(false);
        }
    }

    @Override
    public ActionUpdateThread getActionUpdateThread() {
        return ActionUpdateThread.BGT;
    }

    @Override
    public void update(AnActionEvent event) {
        var project = event.getProject();
        var file = includeFile ? localFile(event) : null;
        event.getPresentation().setEnabled(project != null && project.getBasePath() != null
                && (!includeFile || file != null));
    }

    @Override
    public void actionPerformed(AnActionEvent event) {
        var project = event.getProject();
        if (project == null || project.getBasePath() == null) return;

        // Pass a local file reference. Use line numbers only when the editor belongs to that file.
        String prompt = null;
        if (includeFile) {
            var file = includeFile ? localFile(event) : null;
            if (file == null) return;
            prompt = "File: " + file.getPath();
            var editor = event.getData(CommonDataKeys.EDITOR);
            if (editor != null && file.equals(FileDocumentManager.getInstance().getFile(editor.getDocument()))) {
                var selection = editor.getSelectionModel();
                var document = editor.getDocument();
                int start = selection.hasSelection() ? selection.getSelectionStart() : editor.getCaretModel().getOffset();
                int end = selection.hasSelection() ? selection.getSelectionEnd() - 1 : start;
                prompt += "\nLines: " + lineReference(document.getLineNumber(start) + 1, document.getLineNumber(end) + 1);
            }
        }

        // Delegate to the OS protocol handler with a fixed scheme and encoded parameters.
        try {
            if (!Desktop.isDesktopSupported() || !Desktop.getDesktop().isSupported(Desktop.Action.BROWSE)) {
                throw new IOException("Opening desktop links is unavailable.");
            }
            Desktop.getDesktop().browse(sessionUri(project.getBasePath(), prompt));
        } catch (IOException | UnsupportedOperationException | SecurityException failure) {
            Messages.showErrorDialog(project, "Could not open Codex Desktop. Check that it is installed and handles codex:// links.\n"
                    + failure.getMessage(), "Open in Codex");
        }
    }

    private static VirtualFile localFile(AnActionEvent event) {
        // Resolve the editor document when the keyboard action has no explicit file context.
        VirtualFile file = event.getData(CommonDataKeys.VIRTUAL_FILE);
        var editor = event.getData(CommonDataKeys.EDITOR);
        if (file == null && editor != null) {
            file = FileDocumentManager.getInstance().getFile(editor.getDocument());
        }
        return file != null && file.isValid() && file.isInLocalFileSystem() && !file.isDirectory()
                ? file : null;
    }

    private static String lineReference(int first, int last) {
        return first == last ? Integer.toString(first) : first + "-" + last;
    }

    static URI sessionUri(String directory, String prompt) {
        // UTF-8 encoding keeps spaces, punctuation and non-ASCII paths inside their query parameters.
        String query = "path=" + encode(directory);
        if (prompt != null) query += "&prompt=" + encode(prompt);
        return URI.create("codex://new?" + query);
    }

    private static String encode(String value) {
        return URLEncoder.encode(value, StandardCharsets.UTF_8).replace("+", "%20");
    }
}
