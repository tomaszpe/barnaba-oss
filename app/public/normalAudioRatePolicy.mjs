// Exact existing ladder. Age is deliberately zero: this sample responds to ready audio occupancy.
export function makePlaybackPolicy() {
 const ADAPTIVE_PLAYBACK_ENABLED=true, listenerCatchupMaxRate=1.3, listenerCatchupChunkAgeMs=10000;
const playbackPolicy = {
            currentRate: 1.0,
            choose(queueDepth, ageMs) {
                if (!ADAPTIVE_PLAYBACK_ENABLED) return 1.0;
                const age = Math.max(0, Number(ageMs) || 0);
                const q = Math.max(0, Number(queueDepth) || 0);
                let target = 1.0;
                const maxRate = Math.min(1.5, Math.max(1.0, Number(listenerCatchupMaxRate) || 1.2));
                const highAgeMs = Math.max(1000, Number(listenerCatchupChunkAgeMs) || 10000);
                if (q > 6 || age > highAgeMs) target = maxRate;
                else if (q >= 4 || age >= 6000) target = 1.15;
                else if (q >= 2 || age >= 3000) target = 1.08;

                // Hysteresis: avoid changing speed on every chunk around thresholds.
                if (target < this.currentRate) {
                    if (this.currentRate >= maxRate && (q > 5 || age > highAgeMs - 1000)) target = maxRate;
                    else if (this.currentRate >= 1.15 && (q >= 3 || age >= 5000)) target = 1.15;
                    else if (this.currentRate >= 1.08 && (q >= 1 || age >= 2000)) target = 1.08;
                }

                this.currentRate = Math.min(maxRate, Math.max(1.0, target));
                return this.currentRate;
            }
        };
 return {choose(q) { return playbackPolicy.choose(q, 0); }};
}
