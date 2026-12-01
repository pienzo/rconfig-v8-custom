<?php

use Illuminate\Database\Migrations\Migration;
use Illuminate\Database\Schema\Blueprint;
use Illuminate\Support\Facades\Schema;

return new class extends Migration
{
    public function up(): void
    {
        Schema::table('external_backup_check_runs', function (Blueprint $table) {
            $table->json('stability_baseline')->nullable();
        });
    }

    public function down(): void
    {
        Schema::table('external_backup_check_runs', function (Blueprint $table) {
            $table->dropColumn('stability_baseline');
        });
    }
};
