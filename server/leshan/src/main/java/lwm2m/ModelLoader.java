/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.stream.Stream;

import org.eclipse.leshan.core.model.InvalidDDFFileException;
import org.eclipse.leshan.core.model.InvalidModelException;
import org.eclipse.leshan.core.model.ObjectLoader;
import org.eclipse.leshan.core.model.ObjectModel;

/**
 * Loads the LwM2M object models from the built-in OMA XML directory and an
 * optional customer directory. Each Object ID may be defined only once.
 */
public final class ModelLoader {
    public static final String BUILTIN_DIR_ENV = "FLOWNEXUS_LWM2M_BUILTIN_MODELS_DIR";
    public static final String CUSTOM_DIR_ENV = "FLOWNEXUS_LWM2M_MODELS_DIR";
    public static final String DEFAULT_BUILTIN_DIR = "/app/lwm2m-models";
    public static final int REGISTRATION_OBJECT_ID = 10240;

    /** Raised when the model directories cannot be loaded. */
    public static class ModelLoadException extends Exception {
        private static final long serialVersionUID = 1L;

        ModelLoadException(String message) {
            super(message);
        }

        ModelLoadException(String message, Throwable cause) {
            super(message, cause);
        }
    }

    /** The resolved directories; customDir is null when no customer directory is configured. */
    public record Dirs(Path builtinDir, Path customDir) {
    }

    private ModelLoader() {
    }

    public static Dirs dirsFromEnv(Map<String, String> env) {
        String builtin = env.getOrDefault(BUILTIN_DIR_ENV, "").trim();
        String custom = env.getOrDefault(CUSTOM_DIR_ENV, "").trim();
        return new Dirs(Path.of(builtin.isEmpty() ? DEFAULT_BUILTIN_DIR : builtin),
                custom.isEmpty() ? null : Path.of(custom));
    }

    public static List<ObjectModel> load(Dirs dirs) throws ModelLoadException {
        Map<Integer, String> sources = new LinkedHashMap<>();
        List<ObjectModel> models = new ArrayList<>();
        loadDir(dirs.builtinDir(), BUILTIN_DIR_ENV, sources, models);
        if (models.isEmpty()) {
            throw new ModelLoadException("No object models found in " + dirs.builtinDir());
        }
        if (dirs.customDir() != null) {
            loadDir(dirs.customDir(), CUSTOM_DIR_ENV, sources, models);
        }
        return models;
    }

    private static void loadDir(Path dir, String envName, Map<Integer, String> sources, List<ObjectModel> models)
            throws ModelLoadException {
        if (!Files.isDirectory(dir) || !Files.isReadable(dir)) {
            throw new ModelLoadException(envName + " is not a readable directory: " + dir);
        }
        List<Path> files;
        try (Stream<Path> entries = Files.list(dir)) {
            files = entries.filter(p -> p.getFileName().toString().endsWith(".xml"))
                    .filter(Files::isRegularFile)
                    .sorted()
                    .toList();
        } catch (IOException e) {
            throw new ModelLoadException("Cannot list " + dir, e);
        }
        for (Path file : files) {
            for (ObjectModel model : loadFile(file)) {
                if (model.id == REGISTRATION_OBJECT_ID) {
                    throw new ModelLoadException("Object " + REGISTRATION_OBJECT_ID
                            + " is reserved for flownexus registration events: " + file);
                }
                String previous = sources.putIfAbsent(model.id, file.toString());
                if (previous != null) {
                    throw new ModelLoadException(
                            "Object " + model.id + " is defined in both " + previous + " and " + file);
                }
                models.add(model);
            }
        }
    }

    private static List<ObjectModel> loadFile(Path file) throws ModelLoadException {
        try (InputStream in = Files.newInputStream(file)) {
            return ObjectLoader.loadDdfFile(in, file.toString(), true);
        } catch (IOException | InvalidDDFFileException | InvalidModelException e) {
            Throwable root = e;
            while (root.getCause() != null) {
                root = root.getCause();
            }
            throw new ModelLoadException("Invalid object model file " + file + ": " + root.getMessage(), e);
        }
    }
}
