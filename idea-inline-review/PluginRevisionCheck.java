import java.nio.file.*;
import java.util.*;

/** Checks the plugin's actual live-file revision guard against a disposable Git repository. */
class PluginRevisionCheck {
    private static String git(Path root, String... args) throws Exception {
        var command = new ArrayList<>(List.of("git", "-C", root.toString()));
        command.addAll(List.of(args));
        var process = new ProcessBuilder(command).redirectErrorStream(true).start();
        String output = new String(process.getInputStream().readAllBytes(), java.nio.charset.StandardCharsets.UTF_8);
        if (process.waitFor() != 0) throw new AssertionError(output);
        return output.strip();
    }

    public static void main(String[] args) throws Exception {
        Path root = Path.of(args[0]);
        git(root, "init", "-q", "-b", "main");
        Files.writeString(root.resolve("Sample.java"), "baseline\n");
        git(root, "add", ".");
        git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "baseline");
        String head = git(root, "rev-parse", "HEAD");
        var reviewClass = Class.forName("codex.batchreview.ReviewBatchAction$Review");
        var fileClass = Class.forName("codex.batchreview.ReviewBatchAction$FileChange");
        var reviewConstructor = reviewClass.getDeclaredConstructors()[0];
        reviewConstructor.setAccessible(true);
        var review = reviewConstructor.newInstance(null, List.of());
        var fileConstructor = fileClass.getDeclaredConstructors()[0];
        fileConstructor.setAccessible(true);
        var file = fileConstructor.newInstance(root, root.resolve("Sample.java"), "", "", true, true, "main", head);
        var matches = reviewClass.getDeclaredMethod("matchesBatchRevision", fileClass);
        matches.setAccessible(true);
        if (!(boolean) matches.invoke(review, file)) throw new AssertionError("Current revision should match");
        git(root, "checkout", "-qb", "feature");
        if ((boolean) matches.invoke(review, file)) throw new AssertionError("Different branch must be read-only");
        git(root, "checkout", "-q", "main");
        Files.writeString(root.resolve("Sample.java"), "another commit\n");
        git(root, "add", ".");
        git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "later commit");
        if ((boolean) matches.invoke(review, file)) throw new AssertionError("Later HEAD must be read-only");
        var legacy = fileConstructor.newInstance(root, root.resolve("Sample.java"), "", "", true, true, null, null);
        if ((boolean) matches.invoke(review, legacy)) throw new AssertionError("Legacy metadata must be read-only");
        System.out.println("PASS: plugin allows the matching revision and rejects other branches, later HEAD and legacy metadata.");
    }
}
