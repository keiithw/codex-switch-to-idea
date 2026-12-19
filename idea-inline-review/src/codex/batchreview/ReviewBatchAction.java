package codex.batchreview;

import com.google.gson.Gson;
import com.google.gson.JsonParser;
import com.intellij.diff.DiffContentFactory;
import com.intellij.diff.DiffManager;
import com.intellij.diff.DiffRequestFactory;
import com.intellij.diff.merge.MergeResult;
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
import com.intellij.diff.comparison.DiffTooBigException;
import com.intellij.diff.fragments.LineFragment;
import com.intellij.diff.tools.util.text.LineOffsets;
import com.intellij.diff.tools.util.text.LineOffsetsUtil;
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
import java.nio.charset.StandardCharsets;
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
        var batchList = new JBList<BatchEntry>();
        var pending = new JToggleButton("Show pending", true);
        var forceFinish = new JButton("Force finish selected...");
        var retry = new JButton("Retry export");
        var clearHistory = new JButton("Clear history...");
        var fileTree = new Tree(new DefaultMutableTreeNode());
        batchList.setSelectionMode(ListSelectionModel.SINGLE_SELECTION);
        fileTree.setRootVisible(false);
        fileTree.getSelectionModel().setSelectionMode(TreeSelectionModel.SINGLE_TREE_SELECTION);
        var revision = new JBLabel();
        var dialog = new DialogWrapper(project) {
            /** The displayed rows, retained so unchanged refreshes leave the selection and diff intact. */
            private List<BatchEntry> displayed = List.of();
            /** A status query is in flight and owns the next refresh. */
            private boolean refreshing;
            /** The batch whose force-finish or retry is in flight. */
            private Path busyBatch;
            /** Stops applying background results after the chooser has closed. */
            private boolean closed;

            {
                setTitle("Codex Batch Review");
                setOKButtonText("Open Inline Review");
                init();
                refreshBatches();
                // Poll while the chooser is open so completion and failures appear without reopening it.
                var refresh = new javax.swing.Timer(3000, event -> refreshBatches());
                refresh.start();
                Disposer.register(getDisposable(), () -> {
                    closed = true;
                    refresh.stop();
                });
            }

            private void refreshBatches() {
                if (refreshing || closed) return;
                refreshing = true;
                boolean includePending = pending.isSelected();
                CompletableFuture.supplyAsync(() -> readBatchEntries(root, runtime, includePending))
                        .whenComplete((entries, failure) -> SwingUtilities.invokeLater(() -> {
                            refreshing = false;
                            if (closed) return;
                            if (includePending != pending.isSelected()) {
                                refreshBatches();
                                return;
                            }
                            if (failure != null) {
                                if (displayed.isEmpty()) revision.setText("Unable to read the batch list.");
                                return;
                            }
                            showBatchEntries(entries);
                        }));
            }

            private void showBatchEntries(List<BatchEntry> entries) {
                if (displayed.equals(entries)) return;
                // Preserve the chosen batch and file if another row's status changes.
                BatchEntry previous = batchList.getSelectedValue();
                Object selectedFile = fileTree.getLastSelectedPathComponent() instanceof DefaultMutableTreeNode node
                        ? node.getUserObject() : null;
                displayed = entries;
                batchList.setListData(entries.toArray(BatchEntry[]::new));
                int index = -1;
                for (int i = 0; i < entries.size(); i++) {
                    if (previous != null && entries.get(i).path().equals(previous.path())) {
                        index = i;
                        break;
                    }
                }
                batchList.clearSelection();
                if (entries.isEmpty()) return;
                batchList.setSelectedIndex(Math.max(0, index));
                if (index >= 0 && selectedFile instanceof ChangedFile file) {
                    var fileNodes = ((DefaultMutableTreeNode) fileTree.getModel().getRoot()).depthFirstEnumeration();
                    while (fileNodes.hasMoreElements()) {
                        var node = (DefaultMutableTreeNode) fileNodes.nextElement();
                        if (file.equals(node.getUserObject())) {
                            selectFile(fileTree, new TreePath(node.getPath()));
                            break;
                        }
                    }
                }
            }

            private void updateBatchButtons() {
                BatchEntry entry = batchList.getSelectedValue();
                boolean available = busyBatch == null && entry != null;
                forceFinish.setEnabled(available && entry.stage() == BatchStage.RECORDING);
                retry.setEnabled(available && entry.stage() == BatchStage.EXPORT_FAILED);
            }

            private void runBatchCommand(BatchEntry entry, String command) {
                if (busyBatch != null) return;
                // The worker lock serializes the operation with automatic export. Keep IDEA responsive while it runs.
                busyBatch = entry.path();
                updateBatchButtons();
                setErrorText(command.equals("--retry-export") ? "Retrying export..." : "Queuing review...");
                CompletableFuture.runAsync(() -> {
                    try {
                        runHookCommand(runtime, command, entry.repository(), entry.path().getFileName().toString());
                    } catch (IOException failure) {
                        throw new java.util.concurrent.CompletionException(failure);
                    }
                }).whenComplete((ignored, failure) -> SwingUtilities.invokeLater(() -> {
                    if (closed) return;
                    busyBatch = null;
                    setErrorText(failure == null ? null : failure.getMessage());
                    refreshBatches();
                    updateBatchButtons();
                }));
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
                    refreshBatches();
                });
                retry.addActionListener(event -> {
                    BatchEntry entry = batchList.getSelectedValue();
                    if (entry != null && entry.stage() == BatchStage.EXPORT_FAILED) {
                        runBatchCommand(entry, "--retry-export");
                    }
                });
                forceFinish.addActionListener(event -> {
                    BatchEntry entry = batchList.getSelectedValue();
                    if (entry == null || entry.stage() != BatchStage.RECORDING) return;
                    Path batch = entry.path();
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
                        runBatchCommand(entry, "--force-finish");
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
                        refreshBatches();
                    }
                });
                fileTree.addTreeSelectionListener(event -> {
                    updateFileButtons.run();
                    if (!(fileTree.getLastSelectedPathComponent() instanceof DefaultMutableTreeNode node)
                            || !(node.getUserObject() instanceof ChangedFile file)) return;
                    BatchEntry entry = batchList.getSelectedValue();
                    if (entry == null) return;
                    Path batch = entry.path();
                    try {
                        preview.showRequest(previewFile(project, batch, file));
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
                    BatchEntry entry = batchList.getSelectedValue();
                    updateBatchButtons();
                    if (entry == null) {
                        preview.showRequest(new MessageDiffRequest("No batch selected."));
                        return;
                    }
                    Path batch = entry.path();
                    revision.setText(entry.repository() + "  |  " + entry.stage().label);
                    revision.setToolTipText(revision.getText());
                    // Pending batches show the stage and the latest failure in the existing preview pane.
                    if (entry.stage() != BatchStage.READY) {
                        preview.showRequest(new MessageDiffRequest(entry.detail()));
                        return;
                    }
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
                        List<ChangedFile> files = manifest.reviewableFiles();
                        setOKActionEnabled(!files.isEmpty());
                        if (files.isEmpty()) {
                            preview.showRequest(new MessageDiffRequest(manifest.Conflicts() == null
                                    || manifest.Conflicts().isEmpty() ? "No files changed."
                                    : "Write ownership could not be confirmed: " + String.join(", ", manifest.Conflicts())));
                        } else {
                            showFiles(fileTree, files);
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
                batchActions.add(retry);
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
                updateBatchButtons();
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
        return dialog.showAndGet() && batchList.getSelectedValue() != null
                ? batchList.getSelectedValue().path() : null;
    }

    private static boolean completed(Path batch) {
        return Files.isRegularFile(batch.resolve("review.json"), LinkOption.NOFOLLOW_LINKS);
    }

    /** Stages surfaced by the chooser, including the snapshot boundary before export. */
    private enum BatchStage {
        /** Codex still owns the open batch. */
        RECORDING("Recording"),
        /** The legacy snapshot still needs to be saved. */
        SAVING("Saving end snapshot"),
        /** A legacy snapshot failed before the export was ready. */
        SNAPSHOT_FAILED("End snapshot failed"),
        /** The saved snapshot is queued or being exported. */
        EXPORTING("Waiting for export"),
        /** Export failed with a saved snapshot available for retry. */
        EXPORT_FAILED("Export failed"),
        /** The review manifest is available. */
        READY("Ready to review"),
        /** Export completed without reviewable changes. */
        NO_CHANGES("No changes"),
        /** The original branch boundary is unavailable. */
        SCOPE_CHANGED("Branch or HEAD changed"),
        /** Only the baseline is available, or the hook could not be queried. */
        UNKNOWN("Status unavailable");

        /** Text displayed beside the batch in the list and in the selection header. */
        private final String label;

        BatchStage(String label) {
            this.label = label;
        }
    }

    /**
     * One chooser row with enough information to act without parsing a label.
     * @param path local batch directory
     * @param repository repository path recorded by the hook or baseline
     * @param stage latest known recording or export stage
     * @param detail display text or the latest failure, shown in the preview pane
     */
    private record BatchEntry(Path path, String repository, BatchStage stage, String detail) {
        @Override public String toString() {
            return path.getFileName() + " [" + stage.label + "]  |  " + repository;
        }
    }

    /**
     * A recording batch or a queued job returned by the companion's status command.
     * @param batch identifier of the snapshot directory
     * @param repo repository recorded in the hook database
     * @param phase recording state used by older shared batches
     * @param pinned whether the export can reuse an already saved snapshot
     * @param error latest snapshot or export failure
     */
    private record HookBatch(String batch, String repo, String phase, int pinned, String error) {}

    /**
     * Lifecycle data from the installed hook.
     * @param active batches using the legacy shared recorder
     * @param turnBatches batches still recording in the current per-turn recorder
     * @param pending jobs waiting for snapshot capture or export
     */
    private record HookBatchStatus(List<HookBatch> active, List<HookBatch> turnBatches, List<HookBatch> pending) {}

    private static List<BatchEntry> readBatchEntries(Path root, Path runtime, boolean includePending) {
        Map<String, HookBatch> recording = new HashMap<>();
        Map<String, HookBatch> pending = new HashMap<>();
        String unavailable = "The hook no longer reports this batch.";
        Gson gson = new Gson();
        if (includePending) {
            // Prefer the durable queue to filesystem guesses and preserve existing completed reviews when it is unavailable.
            try {
                HookBatchStatus status = gson.fromJson(runHookCommand(runtime, "--status"), HookBatchStatus.class);
                if (status.active() != null) status.active().forEach(row -> recording.put(row.batch(), row));
                if (status.turnBatches() != null) status.turnBatches().forEach(row -> recording.put(row.batch(), row));
                if (status.pending() != null) status.pending().forEach(row -> pending.put(row.batch(), row));
            } catch (IOException | RuntimeException failure) {
                unavailable = "Cannot read hook status. " + failure.getMessage();
            }
        }
        // Read the on-disk markers and list in the same background task as the hook query.
        try {
            var entries = new ArrayList<BatchEntry>();
            for (Path path : listBatches(root, includePending)) {
                String batch = path.getFileName().toString();
                BatchEntry entry = batchEntry(path, recording.get(batch), pending.get(batch), unavailable, gson);
                // Hide completed empty batches while retaining actionable failures and active recordings.
                if (entry.stage() != BatchStage.NO_CHANGES) entries.add(entry);
            }
            return entries;
        } catch (IOException failure) {
            throw new java.io.UncheckedIOException(failure);
        }
    }

    private static BatchEntry batchEntry(Path path, HookBatch recording, HookBatch pending,
                                         String unavailable, Gson gson) {
        // Queued failures take precedence over partial files from an incomplete export.
        if (pending != null && pending.error() != null && !pending.error().isBlank()) {
            BatchStage stage = pending.pinned() == 1 ? BatchStage.EXPORT_FAILED : BatchStage.SNAPSHOT_FAILED;
            return new BatchEntry(path, pending.repo(), stage, pending.error());
        }
        if (completed(path)) return new BatchEntry(path, recordedRepository(path, gson), BatchStage.READY, "");
        if (Files.isRegularFile(path.resolve("branch-conflict.json"))) {
            return new BatchEntry(path, recordedRepository(path, gson), BatchStage.SCOPE_CHANGED,
                    "The original branch or HEAD could not be verified.");
        }
        if (Files.isRegularFile(path.resolve("no-changes.json"))) {
            return new BatchEntry(path, recordedRepository(path, gson), BatchStage.NO_CHANGES,
                    "The batch finished without changes to review.");
        }
        if (pending != null) {
            return pending.pinned() == 1
                    ? new BatchEntry(path, pending.repo(), BatchStage.EXPORTING, "The saved snapshot is queued for export.")
                    : new BatchEntry(path, pending.repo(), BatchStage.SAVING, "Waiting for the end snapshot to be saved.");
        }
        if (recording != null) {
            if ("finish-failed".equals(recording.phase())) {
                return new BatchEntry(path, recording.repo(), BatchStage.SNAPSHOT_FAILED,
                        recording.error() == null ? "The end snapshot could not be saved." : recording.error());
            }
            if ("finishing".equals(recording.phase())) {
                return new BatchEntry(path, recording.repo(), BatchStage.SAVING, "Waiting for the end snapshot to be saved.");
            }
            return new BatchEntry(path, recording.repo(), BatchStage.RECORDING,
                    "Codex is still recording this batch. The review is prepared when the turn ends.");
        }
        return new BatchEntry(path, recordedRepository(path, gson), BatchStage.UNKNOWN, unavailable);
    }

    private static String recordedRepository(Path batch, Gson gson) {
        // Keep older entries selectable even if their baseline metadata cannot be read.
        try {
            Baseline baseline = gson.fromJson(Files.readString(batch.resolve("baseline.json")), Baseline.class);
            if (baseline != null && baseline.Repository() != null && !baseline.Repository().isBlank()) {
                return baseline.Repository();
            }
        } catch (IOException | RuntimeException ignored) {
        }
        return "Repository unavailable";
    }

    /** Provides the Python executable chosen by the companion-script installer. */
    private record HookSettings(String python) {}

    private static String runHookCommand(Path runtime, String... arguments) throws IOException {
        // Pass the repository and batch as individual arguments and preserve Unicode errors from the hook.
        HookSettings settings = new Gson().fromJson(
                Files.readString(runtime.resolve("hook-settings.json")), HookSettings.class);
        if (settings == null || settings.python() == null || settings.python().isBlank()) {
            throw new IOException("Update the companion scripts with Install.ps1.");
        }
        var command = new ArrayList<>(List.of(settings.python(), "-X", "utf8",
                runtime.resolve("codex-batch-hooks.py").toString()));
        Collections.addAll(command, arguments);
        Process process = new ProcessBuilder(command).redirectErrorStream(true).start();
        try {
            String output;
            try (var stream = process.getInputStream()) {
                output = new String(stream.readAllBytes(), StandardCharsets.UTF_8).strip();
            }
            int exitCode = process.waitFor();
            if (exitCode != 0) {
                // Hook failures are JSON, while argument errors and older versions may return plain text.
                try {
                    var message = JsonParser.parseString(output).getAsJsonObject().get("systemMessage");
                    if (message != null) output = message.getAsString();
                } catch (RuntimeException ignored) {
                    // Keep the original diagnostic available when the output is not structured.
                }
                throw new IOException(output.isBlank() ? "Hook exited with code " + exitCode : output);
            }
            return output;
        } catch (InterruptedException failure) {
            Thread.currentThread().interrupt();
            throw new IOException("Interrupted while waiting for the Codex hook.", failure);
        } finally {
            if (process.isAlive()) process.destroy();
        }
    }

    private static List<Path> listBatches(Path root, boolean includePending) throws IOException {
        // Include baselines with unfinished or diagnostic states when the chooser requests them.
        try (Stream<Path> entries = Files.list(root)) {
            return entries.filter(batch -> Files.isDirectory(batch, LinkOption.NOFOLLOW_LINKS))
                    .filter(batch -> completed(batch) || (includePending
                            && Files.isRegularFile(batch.resolve("baseline.json"))))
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

    /**
     * A visible snapshot entry. Conflict snapshots contain observations with uncertain ownership.
     * @param path path relative to the reviewed repository
     * @param conflicted whether this entry uses the read-only conflict snapshots
     */
    private record ChangedFile(String path, boolean conflicted) {
        @Override public String toString() {
            return Path.of(path).getFileName() + (conflicted ? " (Conflict)" : "");
        }

        String directory(String side) {
            return conflicted ? "conflict-" + side : side;
        }
    }

    private static void showFiles(Tree tree, List<ChangedFile> files) {
        // Build folder nodes in manifest order and keep file paths for loading the snapshots.
        var root = new DefaultMutableTreeNode();
        Map<Path, DefaultMutableTreeNode> folders = new HashMap<>();
        for (ChangedFile file : files) {
            var parent = root;
            Path path = Path.of(file.path());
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
            parent.add(new DefaultMutableTreeNode(file, false));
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

    private static SimpleDiffRequest previewFile(Project project, Path batch, ChangedFile file) throws IOException {
        // Resolve only exported paths and leave missing sides empty for added/deleted files.
        String relative = file.path();
        Path path = Path.of(relative).normalize();
        if (path.isAbsolute() || path.startsWith("..")) throw new IOException("Invalid file path: " + relative);
        var factory = DiffContentFactory.getInstance();
        var type = FileTypeManager.getInstance().getFileTypeByFileName(path.getFileName().toString());
        Path before = batch.resolve(file.directory("before")).resolve(path);
        Path after = batch.resolve(file.directory("after")).resolve(path);
        if (!isTextCandidate(before) || !isTextCandidate(after)) throw new IOException("File exceeds preview size limit.");
        var request = new SimpleDiffRequest(relative,
                Files.exists(before) ? factory.createFromBytes(project, Files.readAllBytes(before), type, relative) : factory.createEmpty(),
                Files.exists(after) ? factory.createFromBytes(project, Files.readAllBytes(after), type, relative) : factory.createEmpty(),
                file.conflicted() ? "Observed before" : "Before snapshot",
                file.conflicted() ? "Observed after (mixed changes possible)" : "After snapshot");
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
        for (ChangedFile change : manifest.reviewableFiles()) {
            String relative = change.path();
            Path path = Path.of(relative).normalize();
            if (path.isAbsolute() || path.startsWith("..")) throw new IOException("Invalid file path: " + relative);
            Path beforePath = batch.resolve(change.directory("before")).resolve(path);
            Path afterPath = batch.resolve(change.directory("after")).resolve(path);
            if (change.conflicted() && !Files.exists(beforePath) && !Files.exists(afterPath)) continue;
            if (!isTextCandidate(beforePath) || !isTextCandidate(afterPath)) continue;
            String before = readText(beforePath);
            String after = readText(afterPath);
            if (before == null || after == null) continue;
            boolean bothSides = Files.isRegularFile(beforePath) && Files.isRegularFile(afterPath);
            FileChange file = new FileChange(repository, repository.resolve(path), before, after, bothSides,
                    Files.isRegularFile(afterPath), manifest.EndBranch(), manifest.EndHead(), change.conflicted());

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

    /**
     * Text captured immediately before and after one supported tool invocation.
     * @param path repository-relative path
     * @param before text observed before the tool ran
     * @param after text observed after the tool ran
     * @param hadBefore whether the file existed before the tool ran
     * @param hasAfter whether the file exists after the tool ran
     * @param conflicted whether the observed changes may include another writer
     */
    record PreviewFile(String path, String before, String after, boolean hadBefore, boolean hasAfter,
                       boolean conflicted) {}

    /** Displays the changed range as a read-only review while the shared batch is recording. */
    static void openPreview(Project project, Path batch, Path repository, List<PreviewFile> files) throws Exception {
        List<Hunk> hunks = new ArrayList<>();
        for (PreviewFile change : files) {
            Path target = repository.resolve(change.path()).normalize();
            if (!target.startsWith(repository) || target.equals(repository)) continue;
            String before = change.before();
            String after = change.after();
            boolean bothSides = change.hadBefore() && change.hasAfter();
            FileChange file = new FileChange(repository, target, before, after, bothSides, change.hasAfter(),
                    null, null, change.conflicted());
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
        Review previous = project.getUserData(ACTIVE_REVIEW);
        // Clear the recording preview if subsequent tools undid every change in this batch.
        if (hunks.isEmpty()) {
            if (previous != null && batch.equals(previous.recordingBatch)) {
                previous.clear();
                project.putUserData(ACTIVE_REVIEW, null);
            }
            return;
        }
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
     * A changed range projected onto the current document.
     * @param start first character of the still-matching text
     * @param end exclusive end of the still-matching text
     */
    private record MappedRange(int start, int end) {}

    private static MappedRange mapRange(List<LineFragment> changes, int start, int end) {
        // Shift past edits before the hunk and reject only overlapping ranges or ambiguous insertions.
        int delta = 0;
        for (LineFragment change : changes) {
            int left = change.getStartOffset1();
            int right = change.getEndOffset1();
            if (start == end && left == right && left == start) return null;
            if (right <= start) {
                delta += change.getEndOffset2() - change.getStartOffset2() - (right - left);
            } else if (left < end) {
                return null;
            }
        }
        return new MappedRange(start + delta, end + delta);
    }

    private static MappedRange locateHunk(String expected, String current, int start, int end) {
        if (expected.equals(current)) return new MappedRange(start, end);
        try {
            // Compare without ignoring whitespace, then verify the exact text at the mapped offsets.
            var changes = ComparisonManager.getInstance().compareLines(expected, current,
                    ComparisonPolicy.DEFAULT, new EmptyProgressIndicator());
            MappedRange mapped = mapRange(changes, start, end);
            return mapped != null && mapped.start() >= 0 && mapped.end() <= current.length()
                    && current.regionMatches(mapped.start(), expected, start, end - start) ? mapped : null;
        } catch (DiffTooBigException tooLarge) {
            return null;
        }
    }

    /**
     * The conflicting section and its three versions. The surrounding live document stays outside the merge.
     * @param currentRange character range to replace in the live document
     * @param current live text in that range
     * @param base text from the active review before applying the undo
     * @param reversed review text after undoing only the selected change
     */
    private record MergeSlice(MappedRange currentRange, String current, String base, String reversed) {}

    private static MergeSlice mergeSlice(List<LineFragment> changes, String expected, String current,
                                         int start, int end, String removed) {
        // Project just the selected hunk. A neighboring edit can share the IDE's larger diff fragment.
        if (mapRange(changes, start, end) != null) return null;
        LineOffsets expectedLines = LineOffsetsUtil.create(expected);
        LineOffsets currentLines = LineOffsetsUtil.create(current);
        boolean emptyHunk = start == end;
        int currentStart = mergeBoundary(changes, expectedLines, currentLines, start, !emptyHunk);
        int currentEnd = mergeBoundary(changes, expectedLines, currentLines, end, emptyHunk);
        if (currentStart < 0 || currentEnd < currentStart || currentEnd > current.length()) return null;
        return new MergeSlice(new MappedRange(currentStart, currentEnd), current.substring(currentStart, currentEnd),
                expected.substring(start, end), removed);
    }

    private static int mergeBoundary(List<LineFragment> changes, LineOffsets expected, LineOffsets current,
                                     int offset, boolean afterInsertion) {
        // Follow shifts in unchanged text and resolve insertions at the selected boundary explicitly.
        int delta = 0;
        for (LineFragment change : changes) {
            int left = change.getStartOffset1();
            int right = change.getEndOffset1();
            if (offset < left) break;
            if (offset == left) {
                return left == right && afterInsertion ? change.getEndOffset2() : change.getStartOffset2();
            }
            if (offset < right) {
                // Split a same-length replacement at matching line boundaries. A partial insertion or
                // deletion has no stable boundary, so leave the current document untouched.
                int line = expected.getLineNumber(offset);
                if (expected.getLineStart(line) != offset
                        || change.getEndLine1() - change.getStartLine1() != change.getEndLine2() - change.getStartLine2()) {
                    return -1;
                }
                return current.getLineStart(change.getStartLine2() + line - change.getStartLine1());
            }
            delta = change.getEndOffset2() - right;
        }
        return offset + delta;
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
     * @param ConflictFiles conflict paths whose observed text was exported, absent in older batches
     * @param EndBranch branch name, or HEAD for a detached checkout
     * @param EndHead exact commit at the snapshot endpoint
     */
    private record Manifest(List<String> Files, List<String> Conflicts, List<String> ConflictFiles,
                            String EndBranch, String EndHead) {
        List<ChangedFile> reviewableFiles() {
            // Keep the owned changes first and treat older manifests as having no conflict text.
            List<ChangedFile> entries = new ArrayList<>();
            Set<String> paths = new HashSet<>();
            for (String path : Files) {
                if (paths.add(path)) entries.add(new ChangedFile(path, false));
            }
            if (ConflictFiles != null) {
                for (String path : ConflictFiles) {
                    if (paths.add(path)) entries.add(new ChangedFile(path, true));
                }
            }
            return entries;
        }
    }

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
        /** True when the snapshots are useful for reading but cannot establish write ownership. */
        final boolean conflicted;
        String expected;
        LightVirtualFile snapshot;

        FileChange(Path repository, Path path, String before, String after, boolean bothSides, boolean hasAfter,
                   String endBranch, String endHead, boolean conflicted) {
            this.repository = repository;
            this.endBranch = endBranch;
            this.endHead = endHead;
            this.path = path;
            this.before = before;
            this.after = after;
            this.expected = after;
            this.bothSides = bothSides;
            this.hasAfter = hasAfter;
            this.conflicted = conflicted;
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
            MappedRange range = !file.conflicted && file.bothSides && document != null
                    && (recordingBatch != null || matchesBatchRevision(file))
                    && ProjectFileIndex.getInstance(project).isInContent(actual)
                    ? locateHunk(file.expected, document.getText(), hunk.start, hunk.end) : null;
            boolean live = range != null;
            VirtualFile target = live ? actual : snapshot(file, actual);
            int start = live ? range.start() : hunk.snapshotStart;
            int end = live ? range.end() : hunk.snapshotEnd;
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
                    + (hunk.file.conflicted ? "   Conflict: write ownership unconfirmed"
                    : live ? "" : "   Snapshot");
            String removed = deletedFile ? "" : hunk.removed;
            boolean decisionsEnabled = recordingBatch == null;
            if (!decisionsEnabled) label = (index + 1) + "/" + hunks.size() + "   Codex editing"
                    + (hunk.file.conflicted ? "   Conflict: write ownership unconfirmed" : "");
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
                        case 2 -> revert(hunk);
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

        private void revert(Hunk hunk) {
            // Reversal reads VFS/project state before entering the write command.
            if (!com.intellij.openapi.application.ApplicationManager.getApplication().isReadAccessAllowed()) {
                com.intellij.openapi.application.ApplicationManager.getApplication().invokeLater(() -> revert(hunk), project.getDisposed());
                return;
            }
            if (project.getUserData(ACTIVE_REVIEW) != this || hunks.get(index) != hunk
                    || "Reverted".equals(hunk.status) || "Resolved".equals(hunk.status)) return;
            if (hunk.file.conflicted) {
                // The observed text may include another writer, so only the review decision is offered.
                Messages.showInfoMessage(project, "Write ownership is unconfirmed. Reverting this observation could overwrite another session's edits.",
                        "Codex Batch Review");
                return;
            }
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
            // Resolve the current project document even when the displayed editor is a snapshot.
            FileChange file = hunk.file;
            VirtualFile actual = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(file.path);
            Document document = actual == null ? null : FileDocumentManager.getInstance().getDocument(actual);
            if (document == null || !document.isWritable() || !ProjectFileIndex.getInstance(project).isInContent(actual)) {
                Messages.showInfoMessage(project, "The project file is unavailable or read-only.", "Codex Batch Review");
                return;
            }

            String original = document.getText();
            String reversed = file.expected.substring(0, hunk.start) + hunk.removed + file.expected.substring(hunk.end);
            MappedRange range = locateHunk(file.expected, original, hunk.start, hunk.end);
            if (range == null) {
                openMerge(hunk, actual, document, original, reversed);
                return;
            }
            if (writeDecision(hunk, actual, document, original,
                    () -> document.replaceString(range.start(), range.end(), hunk.removed))) {
                finishReversal(hunk, reversed, "Reverted");
            }
        }

        private void openMerge(Hunk hunk, VirtualFile actual, Document document, String original, String reversed) {
            try {
                // Merge only the overlapping portion. Accepting either side cannot replace unrelated live lines.
                var changes = ComparisonManager.getInstance().compareLines(hunk.file.expected, original,
                        ComparisonPolicy.DEFAULT, new EmptyProgressIndicator());
                MergeSlice slice = mergeSlice(changes, hunk.file.expected, original, hunk.start, hunk.end, hunk.removed);
                if (slice == null) {
                    Messages.showInfoMessage(project, "The changed lines could not be located safely in the current file.",
                            "Codex Batch Review");
                    return;
                }
                // Edit a detached document until the user confirms the merge result.
                Document output = EditorFactory.getInstance().createDocument(slice.current());
                var request = DiffRequestFactory.getInstance().createMergeRequest(project, actual.getFileType(),
                        output, List.of(slice.current(), slice.base(), slice.reversed()), "Review " + actual.getName(),
                        List.of("Current file", "Snapshot after change", "Undo selected change"), result -> {
                            if (result == MergeResult.CANCEL) return;
                            // Recheck the project document after the dialog, including changes made while it was open.
                            String resolved = output.getText();
                            if (writeDecision(hunk, actual, document, original,
                                    () -> document.replaceString(slice.currentRange().start(), slice.currentRange().end(), resolved))) {
                                finishReversal(hunk, reversed, "Resolved");
                            }
                        });
                DiffManager.getInstance().showMerge(project, request);
            } catch (com.intellij.diff.InvalidDiffRequestException | DiffTooBigException failure) {
                Messages.showErrorDialog(project, failure.getMessage(), "Codex Batch Review");
            }
        }

        private boolean writeDecision(Hunk hunk, VirtualFile actual, Document document, String original, Runnable write) {
            // Validate the review, checkout and exact live content before committing the chosen result.
            if (project.isDisposed() || project.getUserData(ACTIVE_REVIEW) != this || hunks.get(index) != hunk) return false;
            if (actual.isValid() && document.isWritable() && matchesBatchRevision(hunk.file)
                    && FileDocumentManager.getInstance().getDocument(actual) == document
                    && ProjectFileIndex.getInstance(project).isInContent(actual) && document.getText().equals(original)) {
                WriteCommandAction.runWriteCommandAction(project, write);
                return true;
            }
            Messages.showInfoMessage(project, "The checkout or file changed during review. Reopen the review before applying this decision.",
                    "Codex Batch Review");
            return false;
        }

        private void finishReversal(Hunk hunk, String reversed, String status) {
            // Keep offsets in the batch's version so the next operation can remap around other writers again.
            int oldEnd = hunk.end;
            int delta = hunk.removed.length() - (oldEnd - hunk.start);
            hunk.file.expected = reversed;
            hunk.end += delta;
            for (Hunk other : hunks) {
                if (other != hunk && other.file == hunk.file && other.start >= oldEnd) {
                    other.start += delta;
                    other.end += delta;
                }
            }
            hunk.status = status;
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
