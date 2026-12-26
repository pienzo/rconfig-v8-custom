import { mount, flushPromises } from "@vue/test-utils";
import { beforeEach, expect, test, vi } from "vitest";
import axios from "axios";
import PortableSetupPanel from "../PortableSetupPanel.vue";

vi.mock("axios", () => ({
    default: { get: vi.fn(), post: vi.fn() },
}));

const facts = {
    resources: {
        cpu_affinity_millicores: 4000,
        cpu_visible_ceiling_millicores: 2000,
        memory_visible_ceiling_mib: 4096,
        memory_visible_available_mib: 4096,
        application_storage_free_mib: 51200,
    },
    runtime: { managed: false, local_presence: false, automatic_notifications: false },
};
function button(wrapper, label) {
    return wrapper.findAll("button").find((item) => item.text() === label);
}
function embeddedPlan(command) {
    const encoded = command.match(/--plan-b64=([A-Za-z0-9+/=]+)(?= )/)[1];
    return JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(encoded), (char) => char.charCodeAt(0))));
}
beforeEach(() => {
    vi.resetAllMocks();
    axios.get.mockResolvedValue({ data: facts });
});
test("reads resources, selects multiple modes and reviews an unapplied plan", async () => {
    axios.post.mockImplementation(async (_url, workload) => ({
        data: {
            version: 1, applied: false, plan_only: true, workload: { ...workload },
            recommendation: {
                resource_tier: "compact", native_workers_per_supervisor_hint: 2,
                estimated_payload_mib: 225, suggested_backup_space_mib: 5570,
                application_storage_comparison: "above_estimate",
            },
        },
    }));
    const wrapper = mount(PortableSetupPanel);
    await flushPromises();
    expect(axios.get).toHaveBeenCalledWith("/api/settings/portable-setup");
    expect(wrapper.text()).toContain("2 vCPU");
    await button(wrapper, "Avanti").trigger("click");
    await wrapper.find('input[value="managed_sftp"]').setValue(true);
    await wrapper.find("select").setValue("existing_directory");
    await wrapper.find('input[value="telegram"]').setValue(true);
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(axios.post).toHaveBeenCalledWith("/api/settings/portable-setup/plan", expect.objectContaining({
        backup_modes: ["native", "managed_sftp"],
        storage: "existing_directory",
        notification_channels: ["telegram"],
    }));
    expect(wrapper.text()).toContain("Piano non applicato");
    expect(wrapper.text()).toContain("Compatto");
    expect(button(wrapper, "Scarica piano JSON").exists()).toBe(true);
    const commands = wrapper.findAll("pre").map((item) => item.text());
    expect(commands).toHaveLength(2);
    expect(commands[0]).toContain("portable_setup.py --project PROGETTO --plan-b64=");
    expect(embeddedPlan(commands[0])).toEqual((await axios.post.mock.results[0].value).data);
    expect(embeddedPlan(commands[1])).toEqual(embeddedPlan(commands[0]));
    expect(commands[0]).toContain("--enrollment /percorso/enrollment.json");
    expect(commands[0]).toContain("--profile /percorso/provider.json");
    expect(commands[0]).not.toContain("--presence-source");
    expect(commands[0]).toContain("--check");
    expect(commands[1]).toContain("--apply --approval portable-setup-v1");
    expect(wrapper.text()).toContain("Nessuna formattazione");
    await button(wrapper, "Modifica").trigger("click");
    expect(wrapper.find("form").exists()).toBe(true);
    expect(axios.post).toHaveBeenCalledTimes(1);
    wrapper.unmount();
});
test("a forbidden resource request shows no workload form or plan", async () => {
    axios.get.mockRejectedValue({ response: { status: 403 } });
    const wrapper = mount(PortableSetupPanel);
    await flushPromises();
    expect(wrapper.get('[role="alert"]').text()).toContain("amministratori");
    expect(button(wrapper, "Avanti").attributes("disabled")).toBeDefined();
    expect(axios.post).not.toHaveBeenCalled();
    wrapper.unmount();
});
test("unknown measurements remain unknown and invalid input cannot show an applied plan", async () => {
    axios.get.mockResolvedValue({ data: { resources: {}, runtime: facts.runtime } });
    axios.post.mockRejectedValue({ response: { status: 422 } });
    const wrapper = mount(PortableSetupPanel);
    await flushPromises();
    expect(wrapper.text()).toContain("Non rilevabile");
    await button(wrapper, "Avanti").trigger("click");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    expect(wrapper.get('[role="alert"]').text()).toContain("Controlla");
    expect(wrapper.find("form").exists()).toBe(true);
    expect(wrapper.text()).not.toContain("Scarica piano JSON");
    wrapper.unmount();
});

test("native-only plan has a minimal operator command without private inputs", async () => {
    axios.post.mockImplementation(async (_url, workload) => ({
        data: {
            version: 1, applied: false, plan_only: true, workload: { ...workload },
            recommendation: {
                resource_tier: "compact", native_workers_per_supervisor_hint: 2,
                estimated_payload_mib: 225, suggested_backup_space_mib: 5570,
                application_storage_comparison: "above_estimate",
            },
        },
    }));
    const wrapper = mount(PortableSetupPanel);
    await flushPromises();
    await button(wrapper, "Avanti").trigger("click");
    await wrapper.find("form").trigger("submit");
    await flushPromises();
    const commands = wrapper.findAll("pre").map((item) => item.text());
    expect(commands[0]).toMatch(/^python3 -B docker\/production\/portable_setup\.py --project PROGETTO --plan-b64=[A-Za-z0-9+/=]+ --check$/);
    expect(embeddedPlan(commands[0])).toEqual((await axios.post.mock.results[0].value).data);
    expect(commands[1]).not.toMatch(/--profile|--enrollment|--presence-source/);
    expect(axios.post).toHaveBeenCalledTimes(1);
    wrapper.unmount();
});

test("copies the exact check and apply commands and preserves manual copy on clipboard refusal", async () => {
    const original = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const response = {
        version: 1, applied: false, plan_only: true,
        workload: { backup_modes: ["native"], notification_channels: [], storage: "named_volume" },
        recommendation: {
            resource_tier: "compact", native_workers_per_supervisor_hint: 2,
            estimated_payload_mib: 225, suggested_backup_space_mib: 5570,
            application_storage_comparison: "above_estimate",
        },
    };
    axios.post.mockResolvedValue({ data: response });
    const wrapper = mount(PortableSetupPanel);
    try {
        await flushPromises();
        await button(wrapper, "Avanti").trigger("click");
        await wrapper.find("form").trigger("submit");
        await flushPromises();
        const commands = wrapper.findAll("pre").map((item) => item.text());
        await button(wrapper, "Copia verifica").trigger("click");
        await flushPromises();
        expect(writeText).toHaveBeenLastCalledWith(commands[0]);
        expect(wrapper.text()).toContain("Comando copiato");
        await button(wrapper, "Copia applicazione").trigger("click");
        await flushPromises();
        expect(writeText).toHaveBeenLastCalledWith(commands[1]);
        writeText.mockRejectedValueOnce(new Error("clipboard unavailable"));
        await button(wrapper, "Copia verifica").trigger("click");
        await flushPromises();
        expect(wrapper.text()).toContain("Seleziona e copia il comando manualmente");
        expect(wrapper.findAll("pre").map((item) => item.text())).toEqual(commands);
        expect(axios.post).toHaveBeenCalledTimes(1);
    } finally {
        wrapper.unmount();
        if (original) Object.defineProperty(navigator, "clipboard", original);
        else delete navigator.clipboard;
    }
});
