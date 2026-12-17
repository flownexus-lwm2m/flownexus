/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.stream.Collectors;

import org.eclipse.leshan.core.model.ObjectModel;
import org.eclipse.leshan.core.model.ResourceModel.Type;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import lwm2m.ModelLoader.Dirs;
import lwm2m.ModelLoader.ModelLoadException;

/** Loads the contract/lwm2m-models directory, located via the flownexus.lwm2m.models.dir property. */
class ModelLoaderTest {
    private static final Path BUILTIN = Path.of(System.getProperty("flownexus.lwm2m.models.dir"));

    @TempDir
    Path custom;

    private static void writeObject(Path dir, String name, int id) throws IOException {
        Files.writeString(dir.resolve(name), """
                <?xml version="1.0" encoding="utf-8"?>
                <LWM2M xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="http://openmobilealliance.org/tech/profiles/LWM2M-v1_1.xsd">
                  <Object ObjectType="MODefinition">
                    <Name>Custom</Name>
                    <Description1>Test object</Description1>
                    <ObjectID>%d</ObjectID>
                    <ObjectURN>urn:oma:lwm2m:%s:%d</ObjectURN>
                    <LWM2MVersion>1.1</LWM2MVersion>
                    <ObjectVersion>1.0</ObjectVersion>
                    <MultipleInstances>Multiple</MultipleInstances>
                    <Mandatory>Optional</Mandatory>
                    <Resources>
                      <Item ID="0">
                        <Name>Level</Name>
                        <Operations>R</Operations>
                        <MultipleInstances>Single</MultipleInstances>
                        <Mandatory>Mandatory</Mandatory>
                        <Type>Unsigned Integer</Type>
                        <RangeEnumeration></RangeEnumeration>
                        <Units></Units>
                        <Description>Level</Description>
                      </Item>
                    </Resources>
                    <Description2></Description2>
                  </Object>
                </LWM2M>
                """.formatted(id, id < 10241 ? "ext" : "x", id));
    }

    private static Set<Integer> ids(List<ObjectModel> models) {
        return models.stream().map(m -> m.id).collect(Collectors.toSet());
    }

    @Test
    void loadsTheBuiltinModels() throws Exception {
        List<ObjectModel> models = ModelLoader.load(new Dirs(BUILTIN, null));
        assertTrue(ids(models).containsAll(Set.of(0, 1, 3, 5, 3303)), ids(models).toString());
        ObjectModel device = models.stream().filter(m -> m.id == 3).findFirst().orElseThrow();
        assertEquals(Type.OBJLNK, device.resources.get(22).type);
    }

    @Test
    void mergesTheCustomDir() throws Exception {
        writeObject(custom, "32769.xml", 32769);
        int builtinCount = ModelLoader.load(new Dirs(BUILTIN, null)).size();
        List<ObjectModel> models = ModelLoader.load(new Dirs(BUILTIN, custom));
        assertEquals(builtinCount + 1, models.size());
        assertTrue(ids(models).contains(32769));
    }

    @Test
    void rejectsDuplicateObjectIds() throws Exception {
        writeObject(custom, "3303-custom.xml", 3303);
        ModelLoadException e = assertThrows(ModelLoadException.class,
                () -> ModelLoader.load(new Dirs(BUILTIN, custom)));
        assertTrue(e.getMessage().contains("Object 3303"), e.getMessage());
    }

    @Test
    void rejectsTheReservedRegistrationObject() throws Exception {
        writeObject(custom, "10240.xml", 10240);
        ModelLoadException e = assertThrows(ModelLoadException.class,
                () -> ModelLoader.load(new Dirs(BUILTIN, custom)));
        assertTrue(e.getMessage().contains("reserved"), e.getMessage());
    }

    @Test
    void rejectsDuplicatesWithinTheCustomDir() throws Exception {
        writeObject(custom, "a.xml", 32769);
        writeObject(custom, "b.xml", 32769);
        assertThrows(ModelLoadException.class, () -> ModelLoader.load(new Dirs(BUILTIN, custom)));
    }

    @Test
    void rejectsAMissingCustomDir() {
        ModelLoadException e = assertThrows(ModelLoadException.class,
                () -> ModelLoader.load(new Dirs(BUILTIN, custom.resolve("missing"))));
        assertTrue(e.getMessage().contains(ModelLoader.CUSTOM_DIR_ENV), e.getMessage());
    }

    @Test
    void rejectsAMissingOrEmptyBuiltinDir() {
        assertThrows(ModelLoadException.class, () -> ModelLoader.load(new Dirs(custom.resolve("missing"), null)));
        assertThrows(ModelLoadException.class, () -> ModelLoader.load(new Dirs(custom, null)));
    }

    @Test
    void rejectsAnInvalidFile() throws Exception {
        Files.writeString(custom.resolve("broken.xml"), "<LWM2M>");
        assertThrows(ModelLoadException.class, () -> ModelLoader.load(new Dirs(BUILTIN, custom)));
    }

    @Test
    void readsTheDirsFromTheEnvironment() {
        Dirs defaults = ModelLoader.dirsFromEnv(Map.of(ModelLoader.CUSTOM_DIR_ENV, " "));
        assertEquals(Path.of(ModelLoader.DEFAULT_BUILTIN_DIR), defaults.builtinDir());
        assertNull(defaults.customDir());

        Dirs set = ModelLoader.dirsFromEnv(Map.of(
                ModelLoader.BUILTIN_DIR_ENV, "/a", ModelLoader.CUSTOM_DIR_ENV, "/b"));
        assertEquals(Path.of("/a"), set.builtinDir());
        assertEquals(Path.of("/b"), set.customDir());
    }
}
