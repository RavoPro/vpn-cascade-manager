(function () {
    "use strict";

    const indicator = document.getElementById(
        "vpn-sidebar-health"
    );

    if (!indicator) return;

    async function updateHealth() {
        let healthy = false;

        const controller = new AbortController();
        const timer = setTimeout(
            () => controller.abort(), 4000
        );

        try {
            const response = await fetch("/api/status", {
                cache: "no-store",
                signal: controller.signal
            });

            if (response.ok) {
                const s = await response.json();

                const checked = s.checked_at
                    ? Date.parse(s.checked_at)
                    : NaN;

                const stale = !Number.isFinite(checked) ||
                    Date.now() - checked >
                    Math.max(20000, 2 * (s.interval || 5) * 1000 + 10000);

                healthy = Boolean(
                    !stale &&
                    !s.stale &&
                    !s.routing_error &&
                    !s.error
                );
            }
        } catch (error) {
            healthy = false;
        } finally {
            clearTimeout(timer);
        }

        indicator.textContent = healthy
            ? "● Failover активен"
            : "● Failover: нет подтверждения";

        indicator.classList.toggle(
            "warning", !healthy
        );

        setTimeout(updateHealth, 5000);
    }

    updateHealth();
})();
