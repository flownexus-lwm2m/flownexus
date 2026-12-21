/* Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

package lwm2m;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.util.Map;

import org.junit.jupiter.api.Test;

class LeshanSvrTest {
    @Test
    void defaultsQueueModeAwakeSecondsWhenUnsetOrBlank() {
        assertEquals(93, LeshanSvr.queueModeAwakeSeconds(Map.of()));
        assertEquals(93, LeshanSvr.queueModeAwakeSeconds(Map.of(LeshanSvr.QUEUE_MODE_AWAKE_ENV, "  ")));
    }

    @Test
    void parsesPositiveQueueModeAwakeSeconds() {
        assertEquals(10, LeshanSvr.queueModeAwakeSeconds(Map.of(LeshanSvr.QUEUE_MODE_AWAKE_ENV, "10")));
        assertEquals(15, LeshanSvr.queueModeAwakeSeconds(Map.of(LeshanSvr.QUEUE_MODE_AWAKE_ENV, " 15 ")));
    }

    @Test
    void rejectsInvalidQueueModeAwakeSeconds() {
        assertThrows(IllegalArgumentException.class,
                () -> LeshanSvr.queueModeAwakeSeconds(Map.of(LeshanSvr.QUEUE_MODE_AWAKE_ENV, "0")));
        assertThrows(IllegalArgumentException.class,
                () -> LeshanSvr.queueModeAwakeSeconds(Map.of(LeshanSvr.QUEUE_MODE_AWAKE_ENV, "-5")));
        assertThrows(IllegalArgumentException.class,
                () -> LeshanSvr.queueModeAwakeSeconds(Map.of(LeshanSvr.QUEUE_MODE_AWAKE_ENV, "abc")));
        assertThrows(IllegalArgumentException.class,
                () -> LeshanSvr.queueModeAwakeSeconds(
                        Map.of(LeshanSvr.QUEUE_MODE_AWAKE_ENV, String.valueOf(Integer.MAX_VALUE))));
    }
}
