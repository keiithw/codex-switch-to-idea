package codex.batchreview;

import com.google.gson.Gson;
import com.intellij.diff.DiffContentFactory;
import com.intellij.diff.impl.DiffRequestProcessor;
import com.intellij.diff.requests.DiffRequest;
import com.intellij.diff.util.DiffUserDataKeysEx;
import com.intellij.openapi.actionSystem.CustomShortcutSet;
import com.intellij.openapi.util.Disposer;
import com.intellij.ui.treeStructure.Tree;
import javax.swing.tree.*;
import java.awt.event.KeyEvent;
import com.intellij.diff.requests.MessageDiffRequest;
import com.intellij.diff.requests.SimpleDiffRequest;
import com.intellij.diff.util.DiffUserDataKeys;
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
import com.intellij.util.messages.MessageBusConnection;
import com.intellij.openapi.progress.EmptyProgressIndicator;
import com.intellij.openapi.project.DumbAwareAction;
import com.intellij.openapi.project.Project;
import com.intellij.openapi.roots.ProjectFileIndex;
import com.intellij.openapi.ui.DialogWrapper;
import com.intellij.openapi.ui.Messages;
import com.intellij.openapi.fileTypes.FileTypeManager;
import com.intellij.ui.components.JBList;
import com.intellij.ui.components.JBScrollPane;
import com.intellij.ui.components.JBLabel;
import com.intellij.ui.JBSplitter;
import javax.swing.*;
import com.intellij.openapi.vfs.LocalFileSystem;
import com.intellij.openapi.vfs.VirtualFile;
import com.intellij.testFramework.LightVirtualFile;
import com.intellij.ui.JBColor;

import java.awt.*;
import java.awt.event.MouseEvent;
import java.io.IOException;
import java.nio.file.*;
import java.util.concurrent.CompletableFuture;
import java.util.*;
import java.util.List;
import java.util.stream.Stream;

/** Opens a saved Codex batch and reviews its hunks within IDEA editors. */
public final class ReviewBatchAction extends DumbAwareAction {
    /** The active review per project; IDEA owns the lifetime of the project key and editor. */
    private static final com.intellij.openapi.util.Key<Review> ACTIVE_REVIEW =
            com.intellij.openapi.util.Key.create("codex.batch.review");

    /** Resolves the companion runtime only when the local-app-data environment is available. */
    static Path runtimeDirectory(String localAppData) {
        return localAppData == null || localAppData.isBlank() ? null
                : Path.of(localAppData, "CodexSwitch2IDEA");
    }

    @Override
    public void actionPerformed(AnActionEvent event) {
        Project project = event.getProject();
        if (project == null) return;
        try {
            Path runtime = runtimeDirectory(System.getenv("LOCALAPPDATA"));
            if (runtime == null) {
                Messages.showInfoMessage(project, "The local snapshot directory is unavailable.", "Codex Batch Review");
                return;
            }
            Path root = runtime.resolve("review-batches");
            if (!Files.isDirectory(root)) {
                Messages.showInfoMessage(project, "No saved Codex batches were found.", "Codex Batch Review");
                return;
            }
            Path batch = chooseBatch(project, root, runtime);
            if (batch == null) return;

            // Finalization can complete while the chooser is open.
            if (!Files.isRegularFile(batch.resolve("review.json"))) {
                Messages.showInfoMessage(project, "A review is not available yet. Reopen the list after the batch finishes.",
                        "Codex Batch Review");
                return;
            }
            Review next = load(project, batch);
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

    private static Path chooseBatch(Project project, Path root, Path runtime) {
        var batches = new ArrayList<Path>();
        var batchList = new JBList<String>();
        var pending = new JToggleButton("Show pending");
        var forceFinish = new JButton("Force finish selected...");
        var clearHistory = new JButton("Clear history...");
        Runnable updateForceFinishButton = () -> {
            int selected = batchList.getSelectedIndex();
            forceFinish.setEnabled(pending.isSelected() && selected >= 0 && !completed(batches.get(selected)));
        };
        Runnable refreshBatches = () -> {
            // Preserve the selected batch when changing the filter, if it is still visible.
            int selected = batchList.getSelectedIndex();
            Path previous = selected < 0 ? null : batches.get(selected);
            try {
                List<Path> visible = listBatches(root, pending.isSelected());
                batchList.clearSelection();
                batches.clear();
                batches.addAll(visible);
                batchList.setListData(batches.stream()
                        .map(ReviewBatchAction::batchLabel)
                        .toArray(String[]::new));
                int index = batches.indexOf(previous);
                if (!batches.isEmpty()) batchList.setSelectedIndex(Math.max(0, index));
                updateForceFinishButton.run();
            } catch (IOException failure) {
                Messages.showErrorDialog(project, failure.getMessage(), "Codex Batch Review");
            }
        };
        var fileTree = new Tree(new DefaultMutableTreeNode());
        batchList.setSelectionMode(ListSelectionModel.SINGLE_SELECTION);
        fileTree.setRootVisible(false);
        fileTree.getSelectionModel().setSelectionMode(TreeSelectionModel.SINGLE_TREE_SELECTION);
        var revision = new JBLabel();
        var dialog = new DialogWrapper(project) {
            {
                setTitle("Codex Batch Review");
                setOKButtonText("Open Inline Review");
                init();
                refreshBatches.run();
            }

            @Override
            protected JComponent createCenterPanel() {
                // Let IDEA navigate hunks and continue at the adjacent file on a boundary.
                var preview = new DiffRequestProcessor(project) {
                    /** Request for the current file or the current batch status. */
                    private DiffRequest request = new MessageDiffRequest("Review pending.");

                    @Override
                    public void updateRequest(boolean force, DiffUserDataKeysEx.ScrollToPolicy policy) {
                        applyRequest(request, force, policy);
                    }

                    @Override protected boolean hasNextChange(boolean fromDifferences) {
                        return adjacentFile(fileTree, 1) != null;
                    }

                    @Override protected boolean hasPrevChange(boolean fromDifferences) {
                        return adjacentFile(fileTree, -1) != null;
                    }

                    @Override protected void goToNextChange(boolean fromDifferences) {
                        selectFile(fileTree, adjacentFile(fileTree, 1));
                    }

                    @Override protected void goToPrevChange(boolean fromDifferences) {
                        selectFile(fileTree, adjacentFile(fileTree, -1));
                    }

                    void showRequest(DiffRequest next) {
                        request = next;
                        updateRequest();
                    }
                };
                Disposer.register(getDisposable(), preview);
                var previousFile = new JButton("\u2190 Previous file");
                var nextFile = new JButton("Next file \u2192");
                previousFile.addActionListener(event -> selectFile(fileTree, adjacentFile(fileTree, -1)));
                nextFile.addActionListener(event -> selectFile(fileTree, adjacentFile(fileTree, 1)));
                Runnable updateFileButtons = () -> {
                    previousFile.setEnabled(adjacentFile(fileTree, -1) != null);
                    nextFile.setEnabled(adjacentFile(fileTree, 1) != null);
                };
                updateFileButtons.run();
                pending.addActionListener(event -> {
                    pending.setText(pending.isSelected() ? "Hide pending" : "Show pending");
                    refreshBatches.run();
                });
                forceFinish.addActionListener(event -> {
                    int selected = batchList.getSelectedIndex();
                    if (selected < 0 || completed(batches.get(selected))) return;
                    Path batch = batches.get(selected);
                    try {
                        Baseline baseline = new Gson().fromJson(
                                Files.readString(batch.resolve("baseline.json")), Baseline.class);
                        String scope = "turn".equals(baseline.Mode())
                                ? "Finalize the changes already captured for this turn? Unfinished writes will be marked as conflicts."
                                : "Finalize this shared batch using the repository's current files? Its participants will be detached.";
                        int answer = Messages.showYesNoDialog(project,
                                scope + "\n\n" + baseline.Repository(),
                                "Force Finish Pending Review", Messages.getWarningIcon());
                        if (answer != Messages.YES) return;
                        forceFinish.setEnabled(false);
                        CompletableFuture.runAsync(() -> {
                            String failure = forceFinishBatch(runtime, batch, baseline.Repository());
                            SwingUtilities.invokeLater(() -> {
                                if (failure == null) {
                                    Messages.showInfoMessage(project, "The review is being prepared in the background.",
                                            "Codex Batch Review");
                                } else {
                                    Messages.showErrorDialog(project, failure, "Codex Batch Review");
                                }
                                refreshBatches.run();
                            });
                        });
                    } catch (IOException | RuntimeException failure) {
                        Messages.showErrorDialog(project, failure.getMessage(), "Codex Batch Review");
                    }
                });
                clearHistory.addActionListener(event -> {
                    try {
                        int archived = archiveHistory(project, root);
                        if (archived >= 0) {
                            Messages.showInfoMessage(project, "Batches moved to review-history: " + archived,
                                    "Clear Review History");
                        }
                    } catch (IOException failure) {
                        Messages.showErrorDialog(project, failure.getMessage(), "Clear Review History");
                    } finally {
                        refreshBatches.run();
                    }
                });
                fileTree.addTreeSelectionListener(event -> {
                    updateFileButtons.run();
                    if (!(fileTree.getLastSelectedPathComponent() instanceof DefaultMutableTreeNode node)
                            || !(node.getUserObject() instanceof ChangedFile file)) return;
                    Path batch = batches.get(batchList.getSelectedIndex());
                    try {
                        preview.showRequest(previewFile(project, batch, file.path()));
                    } catch (IOException | RuntimeException failure) {
                        preview.showRequest(new MessageDiffRequest("Cannot preview this file: " + failure.getMessage()));
                    }
                });
                // Read the snapshot manifest so the file list and Git revision match the selected batch.
                batchList.addListSelectionListener(event -> {
                    if (event.getValueIsAdjusting()) return;
                    fileTree.setModel(new DefaultTreeModel(new DefaultMutableTreeNode()));
                    updateFileButtons.run();
                    revision.setText("");
                    revision.setToolTipText(null);
                    setOKActionEnabled(false);
                    int selected = batchList.getSelectedIndex();
                    if (selected < 0) {
                        forceFinish.setEnabled(false);
                        preview.showRequest(new MessageDiffRequest("No batch selected."));
                        return;
                    }
                    Path batch = batches.get(selected);
                    forceFinish.setEnabled(pending.isSelected() && !completed(batch));
                    preview.showRequest(new MessageDiffRequest("Review pending."));
                    try {
                        if (!Files.isRegularFile(batch.resolve("review.json"))) return;
                        Gson gson = new Gson();
                        Baseline baseline = gson.fromJson(Files.readString(batch.resolve("baseline.json")), Baseline.class);
                        Manifest manifest = gson.fromJson(Files.readString(batch.resolve("review.json")), Manifest.class);
                        revision.setText(baseline.Repository() + "  |  " + manifest.EndBranch() + "  |  " + manifest.EndHead());
                        revision.setToolTipText(revision.getText());
                        if (manifest.Conflicts() != null && !manifest.Conflicts().isEmpty()) {
                            // Keep uncertain paths visible without offering review or revert for them.
                            revision.setText(revision.getText() + "  |  Conflicts: " + manifest.Conflicts().size());
                            revision.setToolTipText(String.join(", ", manifest.Conflicts()));
                        }
                        setOKActionEnabled(!manifest.Files().isEmpty());
                        if (manifest.Files().isEmpty()) {
                            preview.showRequest(new MessageDiffRequest(manifest.Conflicts() == null
                                    || manifest.Conflicts().isEmpty() ? "No files changed."
                                    : "Write ownership could not be confirmed: " + String.join(", ", manifest.Conflicts())));
                        } else {
                            showFiles(fileTree, manifest.Files());
                        }
                    } catch (IOException | RuntimeException failure) {
                        preview.showRequest(new MessageDiffRequest("Cannot read this batch: " + failure.getMessage()));
                    }
                });

                // Keep the batch and file lists visible beside the before/after preview.
                var left = new JBSplitter(true, 0.55f);
                var batchActions = new JPanel(new FlowLayout(FlowLayout.LEADING, 4, 0));
                batchActions.add(pending);
                batchActions.add(forceFinish);
                batchActions.add(clearHistory);
                var batchPanel = new JPanel(new BorderLayout());
                batchPanel.add(batchActions, BorderLayout.NORTH);
                batchPanel.add(new JBScrollPane(batchList), BorderLayout.CENTER);
                left.setFirstComponent(batchPanel);
                var fileActions = new JPanel(new FlowLayout(FlowLayout.LEADING, 4, 0));
                fileActions.add(previousFile);
                fileActions.add(nextFile);
                var filePanel = new JPanel(new BorderLayout());
                filePanel.add(fileActions, BorderLayout.NORTH);
                filePanel.add(new JBScrollPane(fileTree), BorderLayout.CENTER);
                left.setSecondComponent(filePanel);
                setOKActionEnabled(false);
                preview.showRequest(new MessageDiffRequest("No batch selected."));
                var split = new JBSplitter(false, 0.32f);
                split.setFirstComponent(left);
                split.setSecondComponent(preview.getComponent());
                var panel = new JPanel(new BorderLayout(0, 6));
                panel.add(revision, BorderLayout.NORTH);
                panel.add(split, BorderLayout.CENTER);
                panel.setPreferredSize(new Dimension(1120, 630));
                return panel;
            }

            @Override
            public JComponent getPreferredFocusedComponent() {
                return batchList;
            }
        };
        return dialog.showAndGet() && batchList.getSelectedIndex() >= 0
                ? batches.get(batchList.getSelectedIndex()) : null;
    }

    private static boolean completed(Path batch) {
        return Files.isRegularFile(batch.resolve("review.json"), LinkOption.NOFOLLOW_LINKS);
    }

    /** Show the repository recorded by the snapshot, including for pending and legacy batches. */
    private static String batchLabel(Path batch) {
        String repository = "Repository unavailable";
        try {
            Baseline baseline = new Gson().fromJson(
                    Files.readString(batch.resolve("baseline.json")), Baseline.class);
            if (baseline != null && baseline.Repository() != null && !baseline.Repository().isBlank()) {
                repository = baseline.Repository();
            }
        } catch (IOException | RuntimeException ignored) {
            // Keep older entries selectable even if their baseline metadata cannot be read.
        }
        return batch.getFileName() + (completed(batch) ? "" : " [review pending]") + "  |  " + repository;
    }

    /** Provides the Python executable chosen by the companion-script installer. */
    private record HookSettings(String python) {}

    private static String forceFinishBatch(Path runtime, Path batch, String repository) {
        try {
            HookSettings settings = new Gson().fromJson(
                    Files.readString(runtime.resolve("hook-settings.json")), HookSettings.class);
            if (settings == null || settings.python() == null || settings.python().isBlank()) {
                return "Update the companion scripts with Install.ps1 before force-finishing a batch.";
            }
            Process process = new ProcessBuilder(settings.python(),
                    runtime.resolve("codex-batch-hooks.py").toString(),
                    "--force-finish", repository, batch.getFileName().toString())
                    .redirectErrorStream(true).start();
            byte[] output = process.getInputStream().readAllBytes();
            int exitCode = process.waitFor();
            if (exitCode == 0) return null;
            return new String(output, java.nio.charset.StandardCharsets.UTF_8);
        } catch (Exception failure) {
            return "Could not force-finish the selected batch: " + failure.getMessage();
        }
    }

    private static List<Path> listBatches(Path root, boolean includePending) throws IOException {
        // Read completed reviews first and include eligible pending baselines only on request.
        try (Stream<Path> entries = Files.list(root)) {
            return entries.filter(batch -> Files.isDirectory(batch, LinkOption.NOFOLLOW_LINKS))
                    .filter(batch -> completed(batch) || (includePending
                            && Files.isRegularFile(batch.resolve("baseline.json"))
                            && !Files.exists(batch.resolve("no-changes.json"))
                            && !Files.exists(batch.resolve("branch-conflict.json"))))
                    .sorted(Comparator.comparingLong(ReviewBatchAction::batchActivityTime).reversed())
                    .toList();
        }
    }

    /** Order pending batches by their latest live preview so active work stays visible. */
    private static long batchActivityTime(Path batch) {
        long baseline = batch.resolve("baseline.json").toFile().lastModified();
        long finished = batch.resolve("review.json").toFile().lastModified();
        if (finished != 0) return Math.max(baseline, finished);
        Path notice = batch.getParent().resolveSibling("live-review").resolve(batch.getFileName() + ".json");
        return Math.max(baseline, notice.toFile().lastModified());
    }

    private static int archiveHistory(Project project, Path root) throws IOException {
        // Ask for the retention window before moving any completed reviews out of the chooser.
        var hours = new JSpinner(new SpinnerNumberModel(24, 1, Integer.MAX_VALUE, 1));
        var settings = new DialogWrapper(project) {
            {
                setTitle("Clear Review History");
                setOKButtonText("Move to Archive");
                init();
            }

            @Override protected JComponent createCenterPanel() {
                var panel = new JPanel(new FlowLayout(FlowLayout.LEADING));
                panel.add(new JBLabel("Move completed reviews older than"));
                panel.add(hours);
                panel.add(new JBLabel("h to review-history"));
                return panel;
            }

            @Override protected void doOKAction() {
                try {
                    hours.commitEdit();
                    super.doOKAction();
                } catch (java.text.ParseException failure) {
                    setErrorText("Enter a positive whole number of hours.");
                }
            }
        };
        if (!settings.showAndGet()) return -1;
        long cutoff = System.currentTimeMillis() - ((Number) hours.getValue()).longValue() * 3_600_000L;
        return moveCompletedBefore(root, cutoff);
    }

    private static int moveCompletedBefore(Path root, long cutoff) throws IOException {
        // Preserve the batch directory and its relative contents so it can be restored as a unit.
        Path archive = null;
        int moved = 0;
        for (Path batch : listBatches(root, false)) {
            Path manifest = batch.resolve("review.json");
            if (!completed(batch) || Files.getLastModifiedTime(manifest).toMillis() >= cutoff) continue;
            if (archive == null) {
                Path destination = Files.createDirectories(root.resolveSibling("review-history"));
                archive = Files.createTempDirectory(destination, "cleared-");
            }
            try {
                Files.move(batch, archive.resolve(batch.getFileName()));
                moved++;
            } catch (IOException failure) {
                throw new IOException("Moved " + moved + " batches to " + archive
                        + ". Could not move " + batch.getFileName() + ": " + failure.getMessage(), failure);
            }
        }
        return moved;
    }

    /** Keeps the snapshot-relative path while showing only the filename in the tree. */
    private record ChangedFile(String path) {
        @Override public String toString() {
            return Path.of(path).getFileName().toString();
        }
    }

    private static void showFiles(Tree tree, List<String> files) {
        // Build folder nodes in manifest order and keep file paths for loading the snapshots.
        var root = new DefaultMutableTreeNode();
        Map<Path, DefaultMutableTreeNode> folders = new HashMap<>();
        for (String file : files) {
            var parent = root;
            Path path = Path.of(file);
            for (int i = 0; i < path.getNameCount() - 1; i++) {
                Path folder = path.subpath(0, i + 1);
                var node = folders.get(folder);
                if (node == null) {
                    node = new DefaultMutableTreeNode(path.getName(i).toString());
                    folders.put(folder, node);
                    parent.add(node);
                }
                parent = node;
            }
            parent.add(new DefaultMutableTreeNode(new ChangedFile(file), false));
        }
        // Compress directory chains with no branching. File leaves retain the original relative paths.
        for (int i = 0; i < root.getChildCount(); i++) {
            compactDirectories((DefaultMutableTreeNode) root.getChildAt(i));
        }
        tree.setModel(new DefaultTreeModel(root));
        selectFile(tree, new TreePath(root.getFirstLeaf().getPath()));
    }

    private static void compactDirectories(DefaultMutableTreeNode node) {
        if (!node.getAllowsChildren()) return;
        String first = node.toString();
        String last = first;
        int skipped = 0;
        while (node.getChildCount() == 1 && node.getFirstChild().getAllowsChildren()) {
            var child = (DefaultMutableTreeNode) node.getFirstChild();
            last = child.toString();
            skipped++;
            node.remove(child);
            while (child.getChildCount() > 0) node.add((DefaultMutableTreeNode) child.getFirstChild());
        }
        if (skipped > 0) node.setUserObject(first + (skipped == 1 ? " / " : " / ... / ") + last);
        for (int i = 0; i < node.getChildCount(); i++) {
            compactDirectories((DefaultMutableTreeNode) node.getChildAt(i));
        }
    }

    private static TreePath adjacentFile(Tree tree, int direction) {
        // Walk leaf nodes so a collapsed directory does not hide files from F7.
        if (!(tree.getLastSelectedPathComponent() instanceof DefaultMutableTreeNode node)
                || !(node.getUserObject() instanceof ChangedFile)) return null;
        var next = direction > 0 ? node.getNextLeaf() : node.getPreviousLeaf();
        return next == null ? null : new TreePath(next.getPath());
    }

    private static void selectFile(Tree tree, TreePath path) {
        if (path == null) return;
        tree.setSelectionPath(path);
        tree.scrollPathToVisible(path);
    }

    private static SimpleDiffRequest previewFile(Project project, Path batch, String relative) throws IOException {
        // Resolve only exported paths and leave missing sides empty for added/deleted files.
        Path path = Path.of(relative).normalize();
        if (path.isAbsolute() || path.startsWith("..")) throw new IOException("Invalid file path: " + relative);
        var factory = DiffContentFactory.getInstance();
        var type = FileTypeManager.getInstance().getFileTypeByFileName(path.getFileName().toString());
        Path before = batch.resolve("before").resolve(path);
        Path after = batch.resolve("after").resolve(path);
        if (!isTextCandidate(before) || !isTextCandidate(after)) throw new IOException("File exceeds preview size limit.");
        var request = new SimpleDiffRequest(relative,
                Files.exists(before) ? factory.createFromBytes(project, Files.readAllBytes(before), type, relative) : factory.createEmpty(),
                Files.exists(after) ? factory.createFromBytes(project, Files.readAllBytes(after), type, relative) : factory.createEmpty(),
                "Before snapshot", "After snapshot");
        request.putUserData(DiffUserDataKeys.FORCE_READ_ONLY, true);
        return request;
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

    /** Text captured immediately before and after one supported patch operation. */
    record PreviewFile(String path, String before, String after, boolean hadBefore, boolean hasAfter) {}

    /** Displays the changed range as a read-only review while the shared batch is recording. */
    static void openPreview(Project project, Path batch, Path repository, List<PreviewFile> files) throws Exception {
        List<Hunk> hunks = new ArrayList<>();
        for (PreviewFile change : files) {
            Path target = repository.resolve(change.path()).normalize();
            if (!target.startsWith(repository) || target.equals(repository)) continue;
            String before = change.before();
            String after = change.after();
            boolean bothSides = change.hadBefore() && change.hasAfter();
            FileChange file = new FileChange(repository, target, before, after, bothSides, change.hasAfter(), null, null);
            // Use the same line comparison as the completed review for normal text edits.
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
        if (hunks.isEmpty()) return;
        Review previous = project.getUserData(ACTIVE_REVIEW);
        if (previous != null) previous.clear();
        Review next = new Review(project, hunks, batch);
        project.putUserData(ACTIVE_REVIEW, next);
        next.show();
    }

    /** Switches only the currently displayed preview to its own completed review. */
    static void finishPreview(Project project) throws Exception {
        Review current = project.getUserData(ACTIVE_REVIEW);
        if (current == null || current.recordingBatch == null) return;
        Path batch = current.recordingBatch;
        if (Files.isRegularFile(batch.resolve("branch-conflict.json"))
                || Files.isRegularFile(batch.resolve("no-changes.json"))) {
            current.clear();
            project.putUserData(ACTIVE_REVIEW, null);
        } else if (Files.isRegularFile(batch.resolve("review.json"))) {
            Review completed = load(project, batch);
            if (completed.hunks.isEmpty()) {
                current.clear();
                project.putUserData(ACTIVE_REVIEW, null);
                return;
            }
            // Keep the reader on the same file and nearest changed offset when possible.
            Hunk shown = current.hunks.get(current.index);
            int distance = Integer.MAX_VALUE;
            for (int i = 0; i < completed.hunks.size(); i++) {
                Hunk candidate = completed.hunks.get(i);
                int delta = Math.abs(candidate.start - shown.start);
                if (candidate.file.path.equals(shown.file.path) && delta < distance) {
                    distance = delta;
                    completed.index = i;
                }
            }
            current.clear();
            project.putUserData(ACTIVE_REVIEW, completed);
            completed.show();
        }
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

    /**
     * Identifies the repository and the snapshot format used by the companion scripts.
     * @param Repository absolute repository path
     * @param Mode turn for isolated batches, absent for legacy shared batches
     */
    private record Baseline(String Repository, String Mode) {}

    /**
     * Lists exported paths and the Git revision captured when the batch ended.
     * @param Files relative paths included in the batch
     * @param Conflicts paths with uncertain write ownership, absent in older batches
     * @param EndBranch branch name, or HEAD for a detached checkout
     * @param EndHead exact commit at the snapshot endpoint
     */
    private record Manifest(List<String> Files, List<String> Conflicts, String EndBranch, String EndHead) {}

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
        /** Active shared batch for a read-only preview. Completed reviews have no recording batch. */
        private final Path recordingBatch;
        private int index;
        private Editor editor;
        /** Subscription used while a requested editor tab is opening. */
        private MessageBusConnection openingEditor;
        /** Invalidates delayed editor callbacks after moving to another hunk or closing the review. */
        private long editorRequest;
        private Inlay<?> bar;
        private RangeHighlighter highlight;
        private EditorMouseListener listener;
        /** Updates the button hover appearance and editor cursor. */
        private EditorMouseMotionListener motionListener;

        /** Editor-scoped actions follow the active hunk across files. */
        private final DumbAwareAction nextHunk = DumbAwareAction.create(event -> navigate(1));
        /** Reverse navigation uses the same order as the inline review buttons. */
        private final DumbAwareAction previousHunk = DumbAwareAction.create(event -> navigate(-1));

        Review(Project project, List<Hunk> hunks) {
            this(project, hunks, null);
        }

        Review(Project project, List<Hunk> hunks, Path recordingBatch) {
            this.project = project;
            this.hunks = hunks;
            this.recordingBatch = recordingBatch;
        }

        void clear() {
            // Cancel the pending tab subscription and invalidate any queued decoration.
            editorRequest++;
            if (openingEditor != null) {
                openingEditor.disconnect();
                openingEditor = null;
            }
            if (bar != null) bar.dispose();
            if (highlight != null) highlight.dispose();
            // Remove the old editor bindings before moving or closing the review.
            if (editor != null) {
                nextHunk.unregisterCustomShortcutSet(editor.getContentComponent());
                previousHunk.unregisterCustomShortcutSet(editor.getContentComponent());
            }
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
                com.intellij.openapi.application.ApplicationManager.getApplication().invokeLater(this::show, project.getDisposed());
                return;
            }
            if (project.getUserData(ACTIVE_REVIEW) != this) return;
            clear();
            Hunk hunk = hunks.get(index);
            FileChange file = hunk.file;
            VirtualFile actual = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(file.path);
            Document document = actual == null ? null : FileDocumentManager.getInstance().getDocument(actual);
            // Open the live file only if it belongs to this project and still matches the batch.
            boolean live = file.bothSides && document != null
                    && (recordingBatch != null || matchesBatchRevision(file))
                    && ProjectFileIndex.getInstance(project).isInContent(actual)
                    && document.getText().equals(file.expected);
            VirtualFile target = live ? actual : snapshot(file, actual);
            int start = live ? hunk.start : hunk.snapshotStart;
            int end = live ? hunk.end : hunk.snapshotEnd;
            boolean deletedFile = !file.hasAfter;
            if (deletedFile) end = file.before.length();
            int highlightEnd = end;
            long request = editorRequest;
            var manager = FileEditorManager.getInstance(project);
            var descriptor = new OpenFileDescriptor(project, target, start);
            // Observe the target tab before navigating so asynchronous editors can complete the review.
            var application = com.intellij.openapi.application.ApplicationManager.getApplication();
            Runnable attach = () -> {
                if (editorRequest != request || project.getUserData(ACTIVE_REVIEW) != this
                        || openingEditor == null) return;
                if (!(manager.getSelectedEditor(target) instanceof TextEditor textEditor)) return;
                openingEditor.disconnect();
                openingEditor = null;
                Editor opened = textEditor.getEditor();
                manager.runWhenLoaded(opened, () -> {
                    // A later navigation can supersede this editor while it is still loading.
                    if (opened.isDisposed() || editorRequest != request
                            || project.getUserData(ACTIVE_REVIEW) != this) return;
                    descriptor.navigateIn(opened);
                    editor = opened;
                    decorate(hunk, live, deletedFile, start, highlightEnd);
                });
            };
            openingEditor = project.getMessageBus().connect();
            openingEditor.subscribe(FileEditorManagerListener.FILE_EDITOR_MANAGER, new FileEditorManagerListener() {
                @Override public void fileOpened(FileEditorManager source, VirtualFile opened) {
                    if (target.equals(opened)) application.invokeLater(attach, project.getDisposed());
                }
            });
            descriptor.navigate(true);
            attach.run();
        }

        /** Adds the navigation actions and review decorations after the target editor has loaded. */
        private void decorate(Hunk hunk, boolean live, boolean deletedFile, int start, int end) {
            // Bind navigation only on the editor showing the active review hunk.
            nextHunk.registerCustomShortcutSet(new CustomShortcutSet(KeyEvent.VK_F7), editor.getContentComponent());
            previousHunk.registerCustomShortcutSet(new CustomShortcutSet(
                    KeyStroke.getKeyStroke(KeyEvent.VK_F7, java.awt.event.InputEvent.SHIFT_DOWN_MASK)),
                    editor.getContentComponent());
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
            boolean decisionsEnabled = recordingBatch == null;
            if (!decisionsEnabled) label = (index + 1) + "/" + hunks.size() + "   Codex editing";
            var renderer = new ReviewBar(label, removed, hunk.status, decisionsEnabled);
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
                    if (button < 0 || (!decisionsEnabled && (button == 1 || button == 2))) return;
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
                com.intellij.openapi.application.ApplicationManager.getApplication().invokeLater(() -> revert(hunk, live), project.getDisposed());
                return;
            }
            if (project.getUserData(ACTIVE_REVIEW) != this || hunks.get(index) != hunk || "Reverted".equals(hunk.status)) return;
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

        /** Controls painting and hit testing of review decisions during recording. */
        private final boolean decisionsEnabled;

        ReviewBar(String label, String removed, String status, boolean decisionsEnabled) {
            this.decisionsEnabled = decisionsEnabled;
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
            if (!decisionsEnabled && (button == 1 || button == 2)) return -1;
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
                // Mark unavailable decisions visually as well as ignoring their hit targets.
                if (!decisionsEnabled) {
                    fills[1] = JBColor.GRAY;
                    fills[2] = JBColor.GRAY;
                }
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
