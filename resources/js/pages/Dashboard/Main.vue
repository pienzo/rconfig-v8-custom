<script setup>
import ConfigInfoCards from "@/pages/Dashboard/ConfigInfoCards.vue";
import HealthLatestCards from "@/pages/Dashboard/HealthLatestCards.vue";
import QuickActions from "@/pages/Dashboard/QuickActions.vue";
import SysinfoCards from "@/pages/Dashboard/SysinfoCards.vue";
import DashboardWidgets from "@/pages/Dashboard/DashboardWidgets.vue";
import NewsletterModal from "@/pages/Dashboard/NewsletterModal.vue";
import { onMounted, ref } from "vue";
import { useDashboard } from "@/pages/Dashboard/useDashboard";

const { fetchSysinfo, fetchConfiginfo, fetchHealth, fetchLatestDevices, sysinfo, configinfo, healthLatest, latestDevices, isLoadingSysinfo, isLoadingConfiginfo, isLoadingHealth, isLoadingLatestDevices } = useDashboard();

defineProps({});

// The link is a convenience; the API independently enforces the Admin role.
const isAdmin = document.querySelector('meta[name="user-role"]')?.content.toLowerCase() === "admin";

onMounted(() => {
	fetchSysinfo();
	fetchConfiginfo();
	fetchHealth();
	fetchLatestDevices();
});
</script>

<template>
	<main class="flex flex-col flex-1 gap-4 p-6 dark:bg-rcgray-900">
		<NewsletterModal />
		<div v-if="isAdmin" class="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-card p-3">
			<span class="text-sm font-medium">Setup Wizard</span>
			<RouterLink to="/settings/portable-setup" class="rounded bg-blue-700 px-3 py-2 text-sm text-white">Configure rConfig</RouterLink>
		</div>
		<!-- Main Dashboard Grid -->
		<div class="grid grid-cols-1 xl:grid-cols-12 gap-6 items-start">
			<!-- Primary Stats - Full Width on Mobile, 8 cols on XL -->
			<QuickActions />
			<div class="xl:col-span-12">
				<ConfigInfoCards
					:configinfo="configinfo"
					:is-loading-configinfo="isLoadingConfiginfo"
				/>
			</div>

			<SysinfoCards
				:sysinfo="sysinfo"
				:is-loading-sysinfo="isLoadingSysinfo"
				@refresh="fetchSysinfo(true)"
			/>
			<HealthLatestCards
				:health-latest="healthLatest"
				:is-loading-health="isLoadingHealth"
				:SystemUptime="sysinfo.systemUptime"
				@refresh="fetchHealth"
			/>

			<DashboardWidgets
				:configinfo="configinfo"
				:health-latest="healthLatest"
				:latest-devices="latestDevices"
				:is-loading-latest-devices="isLoadingLatestDevices"
			/>
		</div>
	</main>
</template>
