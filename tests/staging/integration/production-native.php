<?php

use App\Jobs\DeviceDownloadJob;
use App\Models\Category;
use App\Models\Command;
use App\Models\Config;
use App\Models\Device;
use App\Models\Template;
use Illuminate\Contracts\Console\Kernel;
use Illuminate\Support\Env;
use Illuminate\Support\Facades\Bus;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Queue;
use Symfony\Component\Yaml\Yaml;

// Executed inside the disposable CI worker using php -r, never installed.
require 'vendor/autoload.php';
Env::disablePutenv();
$app = require 'bootstrap/app.php';
$app->make(Kernel::class)->bootstrap();

function demand(bool $condition, string $check): void
{
    if (! $condition) {
        fwrite(STDERR, 'PRODUCTION_NATIVE_CHECK_FAILED: ' . $check . "\n");
        exit(1);
    }
}

function enqueueNativeFixture(Device $device): string
{
    return Bus::batch([
        new DeviceDownloadJob($device, 'device', false),
    ])->onConnection('redis')->onQueue('TaskDownloadQueue')->dispatch()->id;
}

$name = 'native-ci-device';
$mode = $argv[1] ?? '';
if ($mode === 'ledger') {
    $tables = ['external_backup_rules', 'external_backup_check_runs',
        'external_backup_delivery_admissions', 'external_backup_file_receipts',
        'local_backup_presence_rules', 'local_backup_presence_runs'];
    $state = [];
    foreach ($tables as $table) {
        $state[$table] = DB::select('CHECKSUM TABLE ' . $table);
    }
    echo hash('sha256', json_encode($state, JSON_THROW_ON_ERROR));

    exit(0);
}

if ($mode === 'seed') {
    $fixture = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
    demand(filter_var($fixture['host'], FILTER_VALIDATE_IP, FILTER_FLAG_IPV4) !== false, 'fixture IPv4');
    demand(is_int($fixture['port']) && $fixture['port'] >= 1024 && $fixture['port'] <= 65535, 'fixture port');
    demand(preg_match('/^[0-9a-f]{64}$/D', $fixture['password']) === 1, 'fixture password format');
    demand(! Device::where('device_name', $name)->exists(), 'fresh synthetic device');
    $original = Template::where('fileName', '/app/rconfig/templates/ios-ssh-noenable.yml')->sole();
    $template = Yaml::parseFile(storage_path() . $original->fileName);
    $template['connect']['isNonInteractiveMode'] = 'on';
    $template['connect']['timeout'] = 15;
    $template['config']['paging'] = 'off';
    $path = '/app/rconfig/templates/native-ci-exec.yml';
    demand(! file_exists(storage_path() . $path), 'fresh template path');
    demand(file_put_contents(storage_path() . $path, Yaml::dump($template, 5)) > 0, 'write fixture template');
    $record = Template::create(['fileName' => $path, 'templateName' => 'Native CI SSH', 'description' => 'Synthetic']);
    $category = Category::create(['categoryName' => 'native-ci-group', 'categoryDescription' => 'Synthetic']);
    $category->command()->attach(Command::where('command', 'show run')->sole()->id);
    $device = Device::create([
        'device_name' => $name, 'device_ip' => $fixture['host'], 'device_port_override' => (string) $fixture['port'],
        'device_username' => 'native-ci', 'device_password' => $fixture['password'], 'device_cred_id' => 0,
        'device_enable_password' => '', 'device_main_prompt' => '#', 'device_enable_prompt' => '#',
        'device_category_id' => $category->id, 'device_template' => $record->id, 'status' => 1,
    ]);
    echo enqueueNativeFixture($device);

    exit(0);
}

if ($mode === 'verify') {
    $batch = Bus::findBatch($argv[2]);
    demand($batch !== null && $batch->totalJobs === 1 && $batch->failedJobs === 0 && ! $batch->cancelled(), 'batch state');
    if (! $batch->finished()) {
        exit(10);
    }
    demand($batch->pendingJobs === 0, 'batch drained');
    $device = Device::where('device_name', $name)->sole();
    $config = Config::where('device_id', $device->id)->sole();
    demand((int) $config->download_status === 1 && $config->command === 'show run', 'native download status');
    demand((int) $config->latest_version === 1, 'latest version');
    $expected = "hostname native-ci\n! synthetic-core-backup\n";
    demand(is_file($config->config_location) && file_get_contents($config->config_location) === $expected, 'native persisted content');
    demand((int) $config->config_filesize === strlen($expected), 'native persisted size');
    if (Queue::connection('redis')->size('TaskDownloadQueue') !== 0) {
        exit(10);
    }
    demand(DB::table('failed_jobs')->count() === 0, 'no failed jobs');
    echo "PRODUCTION_NATIVE_CORE_BACKUP=PASS\n";

    exit(0);
}

demand(false, 'unknown fixture mode');
