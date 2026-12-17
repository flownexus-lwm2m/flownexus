/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m.json;

import static org.junit.jupiter.api.Assertions.assertEquals;

import java.util.Map;

import org.eclipse.leshan.core.node.LwM2mMultipleResource;
import org.eclipse.leshan.core.node.LwM2mNode;
import org.eclipse.leshan.core.node.LwM2mSingleResource;
import org.eclipse.leshan.core.node.ObjectLink;
import org.junit.jupiter.api.Test;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.module.SimpleModule;

class JacksonLwM2mNodeSerializerTest {
    private static final ObjectMapper MAPPER = new ObjectMapper()
            .registerModule(new SimpleModule().addSerializer(LwM2mNode.class, new JacksonLwM2mNodeSerializer()));

    private static JsonNode serialize(LwM2mNode node) {
        return MAPPER.valueToTree(node);
    }

    @Test
    void serializesSingleObjectLinkAsString() {
        JsonNode json = serialize(LwM2mSingleResource.newObjectLinkResource(22, new ObjectLink(3, 0)));
        assertEquals("singleResource", json.get("kind").asText());
        assertEquals("OBJLNK", json.get("type").asText());
        assertEquals("3:0", json.get("value").textValue());
    }

    @Test
    void serializesMultipleObjectLinksAsStrings() {
        JsonNode json = serialize(LwM2mMultipleResource.newObjectLinkResource(22,
                Map.of(0, new ObjectLink(3, 0), 1, new ObjectLink(3303, 2))));
        assertEquals("multiResource", json.get("kind").asText());
        assertEquals("3:0", json.get("values").get("0").textValue());
        assertEquals("3303:2", json.get("values").get("1").textValue());
    }
}
