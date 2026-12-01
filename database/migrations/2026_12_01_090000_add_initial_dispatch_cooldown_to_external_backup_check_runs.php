<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

return new class extends Migration
{
    public function up(): void
    {
        Schema::table('external_backup_check_runs', function (Blueprint $table) {
            $table->dateTime('initial_dispatch_not_before_utc')->nullable();
            $table->index(['status', 'last_observed_at_utc', 'initial_dispatch_not_before_utc', 'deadline_at_utc'], 'ext_bkp_initial_dispatch_idx');
        });
    }

    public function down(): void
    {
        Schema::table('external_backup_check_runs', function (Blueprint $table) {
            $table->dropIndex('ext_bkp_initial_dispatch_idx');
            $table->dropColumn('initial_dispatch_not_before_utc');
        });
    }
};
