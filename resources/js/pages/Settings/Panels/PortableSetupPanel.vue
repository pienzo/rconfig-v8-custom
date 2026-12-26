<script setup>
import axios from "axios";
import { computed, onMounted, ref } from "vue";

const snapshot = ref(null);
const plan = ref(null);
const busy = ref(false);
const error = ref("");
const copyStatus = ref("");
const step = ref(1);
const workload = ref({
    devices: 10,
    backups_per_device_per_day: 1,
    average_backup_kib: 256,
    retention_days: 90,
    storage: "named_volume",
    backup_modes: ["native"],
    notification_channels: [],
});
const modes = [
    { value: "native", label: "Backup nativo (SSH / CLI)", detail: "rConfig scarica la configurazione dal dispositivo." },
    { value: "local_presence", label: "Local Presence", detail: "Verifica metadati dei file depositati in una cartella approvata; non certifica un backup." },
    { value: "managed_sftp", label: "Managed SFTP", detail: "Consegna autenticata, pubblicazione firmata e ricevuta verificata." },
];
const tierLabels = {
    unverified: "Risorse non completamente rilevabili",
    constrained: "Risorse limitate — iniziare con carico minimo",
    compact: "Compatto",
    balanced: "Bilanciato",
    expanded: "Espanso",
};
const comparisonLabels = {
    unverified: "Non rilevabile",
    above_estimate: "Spazio osservato superiore alla stima",
    below_estimate: "Spazio osservato inferiore alla stima",
};
function gib(value) {
    return value == null ? "Non rilevabile" : (value / 1024).toLocaleString("it-IT", { maximumFractionDigits: 2 }) + " GiB";
}
function cpu(value) {
    return value == null ? "Non rilevabile" : (value / 1000).toLocaleString("it-IT", { maximumFractionDigits: 3 }) + " vCPU";
}
async function load() {
    busy.value = true;
    error.value = "";
    copyStatus.value = "";
    snapshot.value = null;
    plan.value = null;
    try {
        const response = await axios.get("/api/settings/portable-setup");
        snapshot.value = response.data;
    } catch (e) {
        error.value = e.response?.status === 403 ? "Configurazione riservata agli amministratori." : "Impossibile rilevare le risorse. Riprova.";
    } finally {
        busy.value = false;
    }
}
async function calculate() {
    busy.value = true;
    error.value = "";
    copyStatus.value = "";
    plan.value = null;
    try {
        const response = await axios.post("/api/settings/portable-setup/plan", workload.value);
        plan.value = response.data;
        step.value = 3;
    } catch (e) {
        error.value = e.response?.status === 422 ? "Controlla i valori, i limiti e seleziona almeno una modalità di backup." : "Impossibile generare il piano.";
    } finally {
        busy.value = false;
    }
}
const operatorCommand = computed(() => {
    if (!plan.value || plan.value.version !== 1 || plan.value.plan_only !== true || plan.value.applied !== false) return "";
    const bytes = new TextEncoder().encode(JSON.stringify(plan.value));
    if (bytes.length > 65536) return "";
    // The plan contains only nonsecret observations and selections. Encoding
    // gives a single shell-safe argument, not a credential or approval token.
    const encoded = btoa(Array.from(bytes, (byte) => String.fromCharCode(byte)).join(""));
    const selected = plan.value.workload;
    const args = ["python3 -B docker/production/portable_setup.py", "--project PROGETTO", "--plan-b64=" + encoded];
    if (selected.backup_modes.includes("managed_sftp")) args.push("--enrollment /percorso/enrollment.json");
    if (selected.backup_modes.includes("local_presence")) args.push("--presence-source /percorso/backup");
    if (selected.notification_channels.length) args.push("--profile /percorso/provider.json");
    return args.join(" ");
});
const checkCommand = computed(() => operatorCommand.value ? operatorCommand.value + " --check" : "");
const applyCommand = computed(() => operatorCommand.value ? operatorCommand.value + " --apply --approval portable-setup-v1" : "");
async function copyCommand(command) {
    if (!command) return;
    try {
        await navigator.clipboard.writeText(command);
        copyStatus.value = "Comando copiato. Sostituisci i segnaposto prima di eseguirlo.";
    } catch {
        copyStatus.value = "Copia automatica non disponibile. Seleziona e copia il comando manualmente.";
    }
}
function download() {
    if (!plan.value || plan.value.plan_only !== true || plan.value.applied !== false) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(plan.value, null, 2) + "\n"], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "rconfig-commissioning-plan.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}
onMounted(load);
</script>

<template>
    <section class="w-full space-y-5 rounded-lg border p-5 text-left" aria-label="Configurazione guidata rConfig">
        <h3 class="text-xl font-semibold">Configurazione guidata</h3>
        <p class="text-sm text-muted-foreground">Scegli le modalità di backup e ottieni un piano di configurazione. Il piano non modifica il sistema, non attiva servizi e non invia notifiche.</p>
        <ol class="flex flex-wrap gap-4 text-sm">
            <li :aria-current="step === 1 ? 'step' : undefined" :class="{ 'font-bold': step === 1 }">1. Risorse</li>
            <li :aria-current="step === 2 ? 'step' : undefined" :class="{ 'font-bold': step === 2 }">2. Carico e funzionalità</li>
            <li :aria-current="step === 3 ? 'step' : undefined" :class="{ 'font-bold': step === 3 }">3. Piano consigliato</li>
        </ol>
        <p v-if="busy" role="status">Attendere…</p>
        <p v-if="error" role="alert" class="text-red-700 dark:text-red-400">{{ error }}</p>
        <div v-if="step === 1" class="space-y-4">
            <dl v-if="snapshot" class="grid gap-3 sm:grid-cols-2">
                <div class="rounded border p-4">
                    <dt class="text-sm text-muted-foreground">CPU: limite osservato del processo</dt>
                    <dd class="text-xl font-semibold">{{ cpu(snapshot.resources.cpu_visible_ceiling_millicores) }}</dd>
                    <dd class="text-xs">CPU visibili: {{ cpu(snapshot.resources.cpu_affinity_millicores) }}</dd>
                </div>
                <div class="rounded border p-4">
                    <dt class="text-sm text-muted-foreground">RAM: limite osservato del processo</dt>
                    <dd class="text-xl font-semibold">{{ gib(snapshot.resources.memory_visible_ceiling_mib) }}</dd>
                    <dd class="text-xs">Disponibile secondo il sistema: {{ gib(snapshot.resources.memory_visible_available_mib) }}</dd>
                </div>
                <div class="rounded border p-4">
                    <dt class="text-sm text-muted-foreground">Spazio libero sul filesystem applicativo</dt>
                    <dd class="text-xl font-semibold">{{ gib(snapshot.resources.application_storage_free_mib) }}</dd>
                </div>
                <div class="rounded border p-4 text-sm">
                    <dt class="font-semibold">Funzionalità: gate correnti</dt>
                    <dd>Managed: {{ snapshot.runtime.managed ? "aperti" : "chiusi" }}</dd>
                    <dd>Local Presence: {{ snapshot.runtime.local_presence ? "aperti" : "chiusi" }}</dd>
                    <dd>Notifiche automatiche: {{ snapshot.runtime.automatic_notifications ? "aperte" : "chiuse" }}</dd>
                </div>
            </dl>
            <p class="text-sm text-muted-foreground">Sono misure visibili dal container applicativo, non risorse riservate all'intero stack. Su un host condiviso verifica anche il carico degli altri servizi.</p>
            <div class="flex gap-2">
                <button class="rounded border px-3 py-2" :disabled="busy" type="button" @click="load">Rileva di nuovo</button>
                <button class="rounded bg-blue-700 px-3 py-2 text-white disabled:opacity-50" :disabled="busy || !snapshot" type="button" @click="step = 2">Avanti</button>
            </div>
        </div>
        <form v-if="step === 2 && snapshot" class="space-y-4" @submit.prevent="calculate">
            <fieldset :disabled="busy" class="grid gap-3 sm:grid-cols-2">
                <legend class="mb-2 font-semibold">Carico previsto (tutte le modalità insieme)</legend>
                <label class="text-sm">Dispositivi
                    <input v-model.number="workload.devices" required type="number" min="1" max="10000" class="mt-1 block w-full rounded border bg-background p-2" />
                </label>
                <label class="text-sm">Backup per dispositivo al giorno
                    <input v-model.number="workload.backups_per_device_per_day" required type="number" min="1" max="24" class="mt-1 block w-full rounded border bg-background p-2" />
                </label>
                <label class="text-sm">Dimensione media (KiB)
                    <input v-model.number="workload.average_backup_kib" required type="number" min="1" max="102400" class="mt-1 block w-full rounded border bg-background p-2" />
                </label>
                <label class="text-sm">Giorni di storico previsti (solo stima)
                    <input v-model.number="workload.retention_days" required type="number" min="1" max="3650" class="mt-1 block w-full rounded border bg-background p-2" />
                </label>
            </fieldset>
            <fieldset :disabled="busy" class="space-y-2">
                <legend class="mb-2 font-semibold">Modalità di backup</legend>
                <label v-for="mode in modes" :key="mode.value" class="flex items-start gap-3 rounded border p-3">
                    <input v-model="workload.backup_modes" type="checkbox" :value="mode.value" class="mt-1" />
                    <span><span class="block font-medium">{{ mode.label }}</span><span class="text-sm text-muted-foreground">{{ mode.detail }}</span></span>
                </label>
            </fieldset>
            <label class="block text-sm">Storage preferito
                <select v-model="workload.storage" :disabled="busy" class="mt-1 block w-full rounded border bg-background p-2">
                    <option value="named_volume">Volume Docker ordinario (consigliato)</option>
                    <option value="existing_directory">Directory esistente approvata (da verificare)</option>
                </select>
            </label>
            <fieldset :disabled="busy" class="space-y-2">
                <legend class="font-semibold">Notifiche desiderate</legend>
                <label v-for="channel in ['email', 'telegram', 'whatsapp']" :key="channel" class="mr-4 inline-flex items-center gap-2">
                    <input v-model="workload.notification_channels" type="checkbox" :value="channel" /> {{ channel }}
                </label>
                <p class="text-sm text-muted-foreground">Nessun invio o credenziale richiesti in questa fase. WhatsApp richiede account e template autorizzati.</p>
            </fieldset>
            <div class="flex flex-wrap gap-2">
                <button class="rounded border px-3 py-2" :disabled="busy" type="button" @click="step = 1">Indietro</button>
                <button class="rounded bg-blue-700 px-3 py-2 text-white disabled:opacity-50" :disabled="busy || workload.backup_modes.length === 0" type="submit">Calcola il piano</button>
            </div>
        </form>
        <div v-if="step === 3 && plan" class="space-y-4">
            <dl class="grid gap-3 sm:grid-cols-2">
                <div class="rounded border p-4">
                    <dt class="text-sm text-muted-foreground">Profilo suggerito</dt>
                    <dd class="font-semibold">{{ tierLabels[plan.recommendation.resource_tier] }}</dd>
                    <dd class="text-sm">Worker nativi per supervisore (indicazione): {{ plan.recommendation.native_workers_per_supervisor_hint }}</dd>
                </div>
                <div class="rounded border p-4">
                    <dt class="text-sm text-muted-foreground">Spazio iniziale consigliato</dt>
                    <dd class="text-xl font-semibold">{{ gib(plan.recommendation.suggested_backup_space_mib) }}</dd>
                    <dd class="text-sm">Payload stimato: {{ gib(plan.recommendation.estimated_payload_mib) }}</dd>
                    <dd class="text-sm">{{ comparisonLabels[plan.recommendation.application_storage_comparison] }}</dd>
                </div>
            </dl>
            <p class="text-sm">Storage: {{ plan.workload.storage === 'named_volume' ? 'Volume Docker' : 'Directory esistente' }}. Verifica separatamente il filesystem effettivamente scelto prima di attivare i backup. La stima include doppio payload e 5 GiB di margine, non il dimensionamento completo del database.</p>
            <p class="text-sm">Modalità: {{ plan.workload.backup_modes.map(mode => modes.find(item => item.value === mode)?.label).join(', ') }}.</p>
            <p class="text-sm">Notifiche: {{ plan.workload.notification_channels.join(', ') || 'nessuna' }}.</p>
            <p class="rounded border p-3 text-sm text-muted-foreground">Piano non applicato. Nessuna regola viene attivata, nessun invio o cancellazione automatica viene impostato.</p>
            <div v-if="operatorCommand" class="space-y-3 rounded border p-4 text-sm">
                <h4 class="font-semibold">Applica il piano sul server Docker</h4>
                <p>Il piano non segreto è già incorporato nei due comandi: non occorre trasferire il JSON. Eseguili dalla directory della release sul server Docker con il progetto Compose e le immagini già selezionati. Sostituisci i segnaposto con i percorsi effettivi.</p>
                <ul v-if="plan.workload.backup_modes.includes('managed_sftp') || plan.workload.backup_modes.includes('local_presence') || plan.workload.notification_channels.length || plan.workload.storage === 'existing_directory'" class="list-disc space-y-1 pl-5">
                    <li v-if="plan.workload.backup_modes.includes('managed_sftp')">Managed SFTP: prepara le regole sospese e il file di enrollment con sole chiavi pubbliche.</li>
                    <li v-if="plan.workload.backup_modes.includes('local_presence')">Local Presence: indica una directory esistente approvata, montata in sola lettura.</li>
                    <li v-if="plan.workload.notification_channels.length">Notifiche: configura il profilo provider privato (0600) sul server, non nel browser. Servono le autorizzazioni dei canali selezionati.</li>
                    <li v-if="plan.workload.storage === 'existing_directory'">Storage scrivibile: aggiungi <code>--app-storage</code> e/o <code>--managed-storage</code> con le directory effettivamente selezionate, se previste dal piano. Nessuna formattazione.</li>
                </ul>
                <div>
                    <p class="mb-1 font-medium">1. Verifica senza modifiche</p>
                    <button class="mb-2 rounded border px-3 py-1" type="button" @click="copyCommand(checkCommand)">Copia verifica</button>
                    <pre class="max-h-40 overflow-auto whitespace-pre-wrap break-all rounded bg-muted p-3"><code>{{ checkCommand }}</code></pre>
                </div>
                <div>
                    <p class="mb-1 font-medium">2. Solo dopo esito positivo, applica</p>
                    <button class="mb-2 rounded border px-3 py-1" type="button" @click="copyCommand(applyCommand)">Copia applicazione</button>
                    <pre class="max-h-40 overflow-auto whitespace-pre-wrap break-all rounded bg-muted p-3"><code>{{ applyCommand }}</code></pre>
                </div>
                <p v-if="copyStatus" role="status">{{ copyStatus }}</p>
                <p class="text-muted-foreground">Il comando verifica e configura le modalità selezionate, poi le notifiche. Le regole dei dispositivi restano sospese. Dopo l'applicazione torna al pannello Risorse e rileva di nuovo lo stato.</p>
            </div>
            <p v-else role="alert" class="text-red-700 dark:text-red-400">Piano non incorporabile. Ricalcola il piano oppure usa il JSON scaricato con l'opzione --plan.</p>
            <div class="flex flex-wrap gap-2">
                <button class="rounded border px-3 py-2" type="button" @click="step = 2; plan = null; copyStatus = ''">Modifica</button>
                <button class="rounded bg-blue-700 px-3 py-2 text-white" type="button" @click="download">Scarica piano JSON</button>
            </div>
        </div>
    </section>
</template>
