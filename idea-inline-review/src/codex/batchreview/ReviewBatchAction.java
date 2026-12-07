package codex.batchreview;

import com.google.gson.Gson;
import com.intellij.diff.comparison.ComparisonManager;
import com.intellij.diff.comparison.ComparisonPolicy;
import com.intellij.openapi.actionSystem.AnActionEvent;
import com.intellij.openapi.command.WriteCommandAction;
import com.intellij.openapi.editor.*;
import com.intellij.openapi.editor.event.EditorMouseEvent;
import com.intellij.openapi.editor.event.EditorMouseListener;
import com.intellij.openapi.editor.event.EditorMouseMotionListener;
import com.intellij.openapi.editor.colors.EditorFontType;
import com.intellij.openapi.editor.ex.EditorEx;
import com.intellij.openapi.editor.markup.*;
import com.intellij.openapi.fileEditor.*;
import com.intellij.openapi.progress.EmptyProgressIndicator;
import com.intellij.openapi.project.DumbAwareAction;
import com.intellij.openapi.project.Project;
import com.intellij.openapi.roots.ProjectFileIndex;
import com.intellij.openapi.ui.Messages;
import com.intellij.openapi.vfs.LocalFileSystem;
import com.intellij.openapi.vfs.VirtualFile;
import com.intellij.testFramework.LightVirtualFile;
import com.intellij.ui.JBColor;

import java.awt.*;
import java.awt.event.MouseEvent;
import java.io.IOException;
import java.nio.file.*;
import java.util.*;
import java.util.List;
import java.util.stream.Stream;

/** Opens a saved Codex batch and reviews its hunks within IDEA editors. */
public final class ReviewBatchAction extends DumbAwareAction {
    /** The active review per project; IDEA owns the lifetime of the project key and editor. */
    private static final com.intellij.openapi.util.Key<Review> ACTIVE_REVIEW =
            com.intellij.openapi.util.Key.create("codex.batch.review");

    @Override
    public void actionPerformed(AnActionEvent event) {
        Project project = event.getProject();
        if (project == null) return;
        try {
            Path root = Path.of(System.getenv("LOCALAPPDATA"), "CodexSwitch2IDEA", "review-batches");
            if (!Files.isDirectory(root)) {
                Messages.showInfoMessage(project, "No saved Codex batches were found.", "Codex Batch Review");
                return;
            }
            List<Path> batches;
            try (Stream<Path> entries = Files.list(root)) {
                batches = entries.filter(p -> Files.isRegularFile(p.resolve("review.json")))
                        .sorted(Comparator.comparingLong((Path p) -> p.resolve("review.json").toFile().lastModified()).reversed())
                        .toList();
            }
            if (batches.isEmpty()) {
                Messages.showInfoMessage(project, "No completed Codex batches were found.", "Codex Batch Review");
                return;
            }
            String[] names = batches.stream().map(p -> p.getFileName().toString()).toArray(String[]::new);
            int chosen = Messages.showChooseDialog(project, "Select a saved batch.", "Codex Batch Review",
                    null, names, names[0]);
            if (chosen < 0) return;

            // A new review replaces the existing visual decorations in this project.
            Review next = load(project, batches.get(chosen));
            if (next.hunks.isEmpty()) {
                Messages.showInfoMessage(project, "This batch has no supported text changes.", "Codex Batch Review");
                return;
            }
            Review previous = project.getUserData(ACTIVE_REVIEW);
            if (previous != null) previous.clear();
            project.putUserData(ACTIVE_REVIEW, next);
            next.show();
        } catch (Exception error) {
            Messages.showErrorDialog(project, "Could not load the batch: " + error.getMessage(), "Codex Batch Review");
        }
    }

    private static Review load(Project project, Path batch) throws Exception {
        if (Files.exists(batch.resolve("branch-conflict.json"))) {
            throw new IOException("This batch crossed a branch boundary and is retained for diagnostics only.");
        }
        Gson gson = new Gson();
        Baseline baseline = gson.fromJson(Files.readString(batch.resolve("baseline.json")), Baseline.class);
        Manifest manifest = gson.fromJson(Files.readString(batch.resolve("review.json")), Manifest.class);
        Path repository = Path.of(baseline.Repository()).toAbsolutePath().normalize();
        List<Hunk> hunks = new ArrayList<>();

        // Only map paths contained within the selected repository and snapshot directories.
        for (String relative : manifest.Files()) {
            Path path = Path.of(relative).normalize();
            if (path.isAbsolute() || path.startsWith("..")) throw new IOException("Invalid file path: " + relative);
            Path beforePath = batch.resolve("before").resolve(path);
            Path afterPath = batch.resolve("after").resolve(path);
            if (!isTextCandidate(beforePath) || !isTextCandidate(afterPath)) continue;
            String before = readText(beforePath);
            String after = readText(afterPath);
            if (before == null || after == null) continue;
            boolean bothSides = Files.isRegularFile(beforePath) && Files.isRegularFile(afterPath);
            FileChange file = new FileChange(repository, repository.resolve(path), before, after, bothSides,
                    Files.isRegularFile(afterPath), manifest.EndBranch(), manifest.EndHead());

            // Keep whole-file additions and deletions visible alongside ordinary edit hunks.
            if (!bothSides) {
                hunks.add(new Hunk(file, 0, after.length(), before));
                continue;
            }
            for (var fragment : ComparisonManager.getInstance().compareLines(before, after,
                    ComparisonPolicy.DEFAULT, new EmptyProgressIndicator())) {
                hunks.add(new Hunk(file, fragment.getStartOffset2(), fragment.getEndOffset2(),
                        before.substring(fragment.getStartOffset1(), fragment.getEndOffset1())));
            }
        }
        return new Review(project, hunks);
    }

    /** Opens the explicitly requested batch after the project has been matched by its content roots. */
    public static void openBatch(Project project, Path batch) throws Exception {
        Review next = load(project, batch);
        if (next.hunks.isEmpty()) throw new IOException("No supported text changes.");
        Review previous = project.getUserData(ACTIVE_REVIEW);
        if (previous != null) previous.clear();
        project.putUserData(ACTIVE_REVIEW, next);
        com.intellij.openapi.wm.WindowManager.getInstance().suggestParentWindow(project).toFront();
        next.show();
    }

    private static boolean isTextCandidate(Path path) throws IOException {
        return !Files.exists(path) || Files.isRegularFile(path) && Files.size(path) <= 512 * 1024;
    }

    private static String readText(Path path) throws IOException {
        if (!Files.exists(path)) return "";
        try {
            String content = Files.readString(path);
            if (content.indexOf(0) >= 0) return null;
            return content.replace("\r\n", "\n").replace('\r', '\n');
        } catch (java.nio.charset.CharacterCodingException ignored) {
            return null;
        }
    }

    /** Binds a batch to the repository containing the live files. */
    private record Baseline(String Repository) {}

    /**
     * Lists exported paths and the Git revision captured when the batch ended.
     * @param Files relative paths included in the batch
     * @param EndBranch branch name, or HEAD for a detached checkout
     * @param EndHead exact commit at the snapshot endpoint
     */
    private record Manifest(List<String> Files, String EndBranch, String EndHead) {}

    /** Holds the before and after text and the last expected live document contents. */
    private static final class FileChange {
        final Path path;
        final String before;
        final String after;
        final boolean bothSides;
        final boolean hasAfter;
        /** Git root used to validate the currently checked-out branch before editing live files. */
        final Path repository;
        /** Branch identity from the completed snapshot; absent in legacy batches. */
        final String endBranch;
        /** Exact HEAD at capture time; prevents applying decisions after a later checkout or reset. */
        final String endHead;
        String expected;
        LightVirtualFile snapshot;

        FileChange(Path repository, Path path, String before, String after, boolean bothSides, boolean hasAfter,
                   String endBranch, String endHead) {
            this.repository = repository;
            this.endBranch = endBranch;
            this.endHead = endHead;
            this.path = path;
            this.before = before;
            this.after = after;
            this.expected = after;
            this.bothSides = bothSides;
            this.hasAfter = hasAfter;
        }
    }

    /** Tracks a single change and its current live offsets, including earlier in-session rollbacks. */
    private static final class Hunk {
        final FileChange file;
        final int snapshotStart;
        final int snapshotEnd;
        final String removed;
        int start;
        int end;
        String status = "Pending";

        Hunk(FileChange file, int start, int end, String removed) {
            this.file = file;
            this.snapshotStart = this.start = start;
            this.snapshotEnd = this.end = end;
            this.removed = removed;
        }
    }

    /** Owns navigation, one active editor decoration, and review decisions for the open batch. */
    private static final class Review {
        private final Project project;
        private final List<Hunk> hunks;
        private int index;
        private Editor editor;
        private Inlay<?> bar;
        private RangeHighlighter highlight;
        private EditorMouseListener listener;
        /** Updates the button hover appearance and editor cursor. */
        private EditorMouseMotionListener motionListener;

        Review(Project project, List<Hunk> hunks) {
            this.project = project;
            this.hunks = hunks;
        }

        void clear() {
            if (bar != null) bar.dispose();
            if (highlight != null) highlight.dispose();
            if (editor != null && !editor.isDisposed()) {
                if (listener != null) editor.removeEditorMouseListener(listener);
                if (motionListener != null) editor.removeEditorMouseMotionListener(motionListener);
                if (editor instanceof EditorEx extended) extended.setCustomCursor(this, null);
            }
            editor = null;
            listener = null;
            motionListener = null;
            bar = null;
            highlight = null;
        }

        void show() {
            // Editor mouse events can arrive without platform model read access.
            if (!com.intellij.openapi.application.ApplicationManager.getApplication().isReadAccessAllowed()) {
                com.intellij.openapi.application.WriteIntentReadAction.run((Runnable) this::show);
                return;
            }
            clear();
            Hunk hunk = hunks.get(index);
            FileChange file = hunk.file;
            VirtualFile actual = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(file.path);
            Document document = actual == null ? null : FileDocumentManager.getInstance().getDocument(actual);
            // Open the live file only if it belongs to this project and still matches the batch.
            boolean live = file.bothSides && document != null
                    && matchesBatchRevision(file)
                    && ProjectFileIndex.getInstance(project).isInContent(actual)
                    && document.getText().equals(file.expected);
            VirtualFile target = live ? actual : snapshot(file, actual);
            int start = live ? hunk.start : hunk.snapshotStart;
            int end = live ? hunk.end : hunk.snapshotEnd;
            boolean deletedFile = !file.hasAfter;
            if (deletedFile) end = file.before.length();
            editor = FileEditorManager.getInstance(project).openTextEditor(
                    new OpenFileDescriptor(project, target, start), true);
            if (editor == null) return;
            if (end > start) {
                TextAttributes colors = new TextAttributes();
                colors.setBackgroundColor(deletedFile
                        ? new JBColor(new Color(255, 222, 222), new Color(97, 53, 55))
                        : new JBColor(new Color(219, 246, 223), new Color(49, 83, 59)));
                highlight = editor.getMarkupModel().addRangeHighlighter(start, end, HighlighterLayer.ADDITIONAL_SYNTAX,
                        colors, HighlighterTargetArea.EXACT_RANGE);
            }
            long completed = hunks.stream().filter(change -> !"Pending".equals(change.status)).count();
            String label = (index + 1) + "/" + hunks.size() + "   " + hunk.status
                    + "   Completed " + completed + "/" + hunks.size()
                    + (live ? "" : "   Read-only snapshot");
            String removed = deletedFile ? "" : hunk.removed;
            var renderer = new ReviewBar(label, removed, hunk.status);
            // Anchor below the final changed line, including wrapped or multi-line hunks.
            int lastLine = editor.getDocument().getLineNumber(Math.max(start, end - 1));
            bar = editor.getInlayModel().addBlockElement(editor.getDocument().getLineEndOffset(lastLine),
                    true, false, 0, renderer);
            listener = new EditorMouseListener() {
                @Override public void mouseExited(EditorMouseEvent event) {
                    updateHover(renderer, -1);
                }

                @Override public void mouseClicked(EditorMouseEvent event) {
                    MouseEvent mouse = event.getMouseEvent();
                    if (mouse.getButton() != MouseEvent.BUTTON1) return;
                    int button = hitButton(renderer, mouse.getPoint());
                    if (button < 0) return;
                    mouse.consume();
                    switch (button) {
                        case 0 -> navigate(-1);
                        case 1 -> { if ("Pending".equals(hunk.status)) hunk.status = "Reviewed"; afterDecision(); }
                        case 2 -> revert(hunk, live);
                        case 3 -> navigate(1);
                        default -> { }
                    }
                }
            };
            motionListener = new EditorMouseMotionListener() {
                @Override public void mouseMoved(EditorMouseEvent event) {
                    updateHover(renderer, hitButton(renderer, event.getMouseEvent().getPoint()));
                }
            };
            editor.addEditorMouseListener(listener);
            editor.addEditorMouseMotionListener(motionListener);
            editor.getScrollingModel().scrollToCaret(ScrollType.CENTER);
        }

        private int hitButton(ReviewBar renderer, Point point) {
            Rectangle bounds = bar == null ? null : bar.getBounds();
            if (bounds == null || !bounds.contains(point)) return -1;
            return renderer.buttonAt(point.x - bounds.x, point.y - bounds.y, editor.getLineHeight());
        }

        private void updateHover(ReviewBar renderer, int button) {
            if (renderer.hovered == button) return;
            renderer.hovered = button;
            if (editor instanceof EditorEx extended) {
                extended.setCustomCursor(this, button < 0 ? null : Cursor.getPredefinedCursor(Cursor.HAND_CURSOR));
            }
            if (editor != null && bar != null && bar.getBounds() != null) {
                editor.getContentComponent().repaint(bar.getBounds());
            }
        }

        private LightVirtualFile snapshot(FileChange file, VirtualFile actual) {
            if (file.snapshot == null) {
                String text = !file.hasAfter ? file.before : file.after;
                var type = actual == null
                        ? com.intellij.openapi.fileTypes.FileTypeManager.getInstance().getFileTypeByFileName(file.path.getFileName().toString())
                        : actual.getFileType();
                file.snapshot = new LightVirtualFile(file.path.getFileName() + " [Codex snapshot]", type, text);
                file.snapshot.setWritable(false);
            }
            return file.snapshot;
        }

        private void afterDecision() {
            // Resume in batch order, skipping completed hunks and wrapping to earlier pending work.
            for (int step = 1; step <= hunks.size(); step++) {
                int candidate = (index + step) % hunks.size();
                if ("Pending".equals(hunks.get(candidate).status)) {
                    index = candidate;
                    show();
                    return;
                }
            }
            clear();
            project.putUserData(ACTIVE_REVIEW, null);
        }

        private void navigate(int direction) {
            index = Math.floorMod(index + direction, hunks.size());
            show();
        }

        private boolean matchesBatchRevision(FileChange file) {
            // Legacy batches remain available as snapshots, but cannot reverse unverified live code.
            return file.endBranch != null && file.endHead != null
                    && file.endBranch.equals(gitRevision(file.repository, "--abbrev-ref", "HEAD"))
                    && file.endHead.equals(gitRevision(file.repository, "--verify", "HEAD"));
        }

        private String gitRevision(Path root, String flag, String ref) {
            Process process = null;
            try {
                // Pass arguments directly and bound the wait so a Git lookup cannot hang the review UI.
                process = new ProcessBuilder("git", "-C", root.toString(), "rev-parse", flag, ref)
                        .redirectErrorStream(true).start();
                if (!process.waitFor(2, java.util.concurrent.TimeUnit.SECONDS) || process.exitValue() != 0) return null;
                return new String(process.getInputStream().readAllBytes(), java.nio.charset.StandardCharsets.UTF_8).strip();
            } catch (InterruptedException interrupted) {
                Thread.currentThread().interrupt();
                return null;
            } catch (IOException unavailable) {
                return null;
            } finally {
                if (process != null && process.isAlive()) process.destroyForcibly();
                if (process != null) {
                    try {
                        process.getInputStream().close();
                        process.getOutputStream().close();
                        process.getErrorStream().close();
                    } catch (IOException ignored) {
                        // The lookup already failed closed if the native process did not complete.
                    }
                }
            }
        }

        private void revert(Hunk hunk, boolean live) {
            // Reversal reads VFS/project state before entering the write command.
            if (!com.intellij.openapi.application.ApplicationManager.getApplication().isReadAccessAllowed()) {
                com.intellij.openapi.application.WriteIntentReadAction.run((Runnable) () -> revert(hunk, live));
                return;
            }
            if ("Reverted".equals(hunk.status)) return;
            if (!matchesBatchRevision(hunk.file)) {
                Messages.showInfoMessage(project, "The branch or HEAD changed, or this batch has no verified revision. No code changed.",
                        "Codex Batch Review");
                return;
            }
            // Restore whole-file deletions or remove batch-added files only while their current state matches.
            if (!hunk.file.bothSides) {
                FileChange file = hunk.file;
                VirtualFile parent = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(file.path.getParent());
                VirtualFile current = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(file.path);
                Document currentDocument = current == null ? null : FileDocumentManager.getInstance().getDocument(current);
                boolean matches = file.hasAfter
                        ? currentDocument != null && currentDocument.getText().equals(file.expected)
                        : current == null;
                if (!matches || parent == null || !ProjectFileIndex.getInstance(project).isInContent(parent)) {
                    Messages.showInfoMessage(project, "The file state has changed. No code changed.", "Codex Batch Review");
                    return;
                }
                WriteCommandAction.runWriteCommandAction(project, () -> {
                    try {
                        if (file.hasAfter) current.delete(this);
                        else parent.createChildData(this, file.path.getFileName().toString())
                                .setBinaryContent(file.before.getBytes(java.nio.charset.StandardCharsets.UTF_8));
                    } catch (IOException failure) {
                        throw new java.io.UncheckedIOException(failure);
                    }
                });
                hunk.status = "Reverted";
                afterDecision();
                return;
            }
            if (!live || editor == null || !editor.getDocument().isWritable()
                    || !editor.getDocument().getText().equals(hunk.file.expected)) {
                Messages.showInfoMessage(project, "The live file does not match this batch. No code changed.",
                        "Codex Batch Review");
                return;
            }
            // Reverse exactly this hunk and move later hunks by the resulting offset delta.
            Document document = editor.getDocument();
            int oldEnd = hunk.end;
            int delta = hunk.removed.length() - (oldEnd - hunk.start);
            WriteCommandAction.runWriteCommandAction(project,
                    () -> document.replaceString(hunk.start, oldEnd, hunk.removed));
            hunk.file.expected = document.getText();
            hunk.end += delta;
            for (Hunk other : hunks) {
                if (other != hunk && other.file == hunk.file && other.start >= oldEnd) {
                    other.start += delta;
                    other.end += delta;
                }
            }
            hunk.status = "Reverted";
            afterDecision();
        }
    }

    /** Renders removed lines with editor font metrics, followed by the action buttons. */
    private static final class ReviewBar implements EditorCustomElementRenderer {
        private final String label;
        private final List<String> oldLines;
        /** Current hunk state, used to choose the progress color. */
        private final String status;
        /** Index of the button under the pointer, or -1 outside the buttons. */
        private int hovered = -1;

        ReviewBar(String label, String removed, String status) {
            this.label = label;
            this.oldLines = removed.lines().limit(6).toList();
            this.status = status;
        }

        /** The button width and gap are shared by painting and hit testing. */
        private static final int BUTTON_WIDTH = 38;
        /** The horizontal distance from one button to the next. */
        private static final int BUTTON_STEP = 46;
        /** Insets keep each button distinct from its neighbors and the editor text. */
        private static final int BUTTON_INSET = 5;
        /** The first row contains the buttons and the review progress. */
        private static final int TOOLBAR_HEIGHT = 36;

        int buttonAt(int x, int y, int lineHeight) {
            y -= oldLines.size() * lineHeight;
            if (x < BUTTON_INSET || y < BUTTON_INSET || y >= 31) return -1;
            int offset = x - BUTTON_INSET;
            int button = offset / BUTTON_STEP;
            return button < 4 && offset % BUTTON_STEP < BUTTON_WIDTH ? button : -1;
        }

        @Override public int calcWidthInPixels(Inlay inlay) { return 780; }
        @Override public int calcHeightInPixels(Inlay inlay) {
            return TOOLBAR_HEIGHT + oldLines.size() * inlay.getEditor().getLineHeight();
        }

        @Override
        public void paint(Inlay inlay, Graphics graphics, Rectangle rect, TextAttributes attributes) {
            Graphics2D surface = (Graphics2D) graphics.create();
            try {
                surface.setRenderingHint(RenderingHints.KEY_ANTIALIASING, RenderingHints.VALUE_ANTIALIAS_ON);
                // Draw old code with the same font, baseline and line height as the editor.
                Editor editor = inlay.getEditor();
                int lineHeight = editor.getLineHeight();
                surface.setFont(editor.getColorsScheme().getFont(EditorFontType.PLAIN));
                for (int i = 0; i < oldLines.size(); i++) {
                    int y = rect.y + i * lineHeight;
                    surface.setColor(new JBColor(new Color(255, 222, 222), new Color(97, 53, 55)));
                    surface.fillRect(rect.x, y, rect.width, lineHeight);
                    surface.setColor(editor.getColorsScheme().getDefaultForeground());
                    surface.drawString(oldLines.get(i), rect.x, y + editor.getAscent());
                }
                int actionTop = rect.y + oldLines.size() * lineHeight;
                surface.setFont(new Font(Font.DIALOG, Font.BOLD, 16));
                String[] captions = {"←", "✓", "×", "→"};
                JBColor navigation = new JBColor(new Color(36, 83, 142), new Color(53, 99, 161));
                Color[] fills = {navigation, new JBColor(new Color(28, 111, 59), new Color(39, 122, 68)),
                        new JBColor(new Color(155, 39, 49), new Color(163, 60, 66)), navigation};
                // Paint individual controls with a border, then show status outside the buttons.
                for (int i = 0; i < captions.length; i++) {
                    int x = rect.x + BUTTON_INSET + i * BUTTON_STEP;
                    int y = actionTop + BUTTON_INSET;
                    surface.setColor(i == hovered ? fills[i].brighter() : fills[i]);
                    surface.fillRoundRect(x, y, BUTTON_WIDTH, 26, 9, 9);
                    surface.setColor(fills[i].darker());
                    surface.drawRoundRect(x, y, BUTTON_WIDTH, 26, 9, 9);
                    surface.setColor(Color.WHITE);
                    int textWidth = surface.getFontMetrics().stringWidth(captions[i]);
                    surface.drawString(captions[i], x + (BUTTON_WIDTH - textWidth) / 2, y + 19);
                }
                surface.setFont(new Font(Font.DIALOG, Font.PLAIN, 13));
                surface.setColor("Pending".equals(status) ? JBColor.foreground() : decisionColor(status));
                surface.drawString(label, rect.x + 195, actionTop + 23);
            } finally {
                surface.dispose();
            }
        }

        private static JBColor decisionColor(String decision) {
            return "Reverted".equals(decision)
                    ? new JBColor(new Color(155, 39, 49), new Color(255, 143, 153))
                    : new JBColor(new Color(28, 111, 59), new Color(118, 218, 150));
        }
    }
}
