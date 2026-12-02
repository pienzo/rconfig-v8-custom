<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

return new class extends Migration
{
    public function up(): void
    {
        Schema::create('external_backup_delivery_admissions', function (Blueprint $table) {
            $table->unsignedBigInteger('check_run_id')->primary();
            $table->integer('device_id');
            $table->char('admission_token', 64)->unique('ext_bkp_admission_nonce_unique');
            $table->char('file_token', 64);
            $table->dateTime('admitted_at_utc');

            $table->foreign(['check_run_id', 'device_id'], 'ext_bkp_admission_run_device_fk')
                ->references(['id', 'device_id'])->on('external_backup_check_runs')
                ->restrictOnDelete();
            $table->unique(['device_id', 'file_token'], 'ext_bkp_admission_device_file_unique');
        });
    }

    public function down(): void
    {
        Schema::dropIfExists('external_backup_delivery_admissions');
    }
};
