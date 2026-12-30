package cn.example.personnel;

import java.util.*;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.*;

@RestController
public class SchemaStatusController {
    private final JdbcTemplate db;
    public SchemaStatusController(JdbcTemplate db){this.db=db;}
    @GetMapping("/api/system/schema")
    public Map<String,Object> schema(){
        var required=List.of("id","owner","request_key","request_digest","title","content","content_sha256","state","version","draft_json","validation_json","employment_snapshot","submit_key","submit_version","transfer_id","created_at","updated_at");
        var actual=db.queryForList("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='material_task'",String.class);
        var missing=required.stream().filter(x->!actual.contains(x)).toList();
        return Map.of("materialReady",missing.isEmpty(),"materialTableExists",!actual.isEmpty(),"missingColumns",missing,
            "repair",actual.isEmpty()?"scripts/repair_material_schema.ps1":"请先备份并人工核对已有表结构；不要覆盖已有材料表。",
            "migration","006_material_tasks.sql");
    }
    @GetMapping("/api/system/change-report-capability")
    public Map<String,Boolean> changeReportCapability(){
        var evidenceTable=db.queryForObject("SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='archive_change_report_evidence'",Integer.class);
        boolean multiReady=false;
        if (evidenceTable != null && evidenceTable == 1) {
            var missing=db.queryForObject("SELECT COUNT(*) FROM archive_change_report r WHERE r.evidence_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM archive_change_report_evidence l WHERE l.report_id=r.id AND l.evidence_id=r.evidence_id)",Long.class);
            multiReady = missing != null && missing == 0;
        }
        // 011 adds the fact version table; applying a claim is refused until every record has one open version.
        var versionTable=db.queryForObject("SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='employment_fact_version'",Integer.class);
        boolean factReady=false;
        if (versionTable != null && versionTable == 1) {
            var unbackfilled=db.queryForObject("SELECT COUNT(*) FROM employment_record r WHERE NOT EXISTS (SELECT 1 FROM employment_fact_version v WHERE v.employment_id=r.id)",Long.class);
            var openMismatch=db.queryForObject("SELECT COUNT(*) FROM employment_record r WHERE (SELECT COUNT(*) FROM employment_fact_version v WHERE v.employment_id=r.id AND v.open_version=1)<>1",Long.class);
            factReady = (unbackfilled == null || unbackfilled == 0) && (openMismatch == null || openMismatch == 0);
        }
        return Map.of("multiEvidenceReady",multiReady,"factVersionReady",factReady);
    }
}
