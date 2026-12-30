package cn.example.personnel;

import java.util.List;
import java.util.Map;
import org.springframework.security.core.Authentication;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/material-tasks")
public class MaterialTaskController {
    private final MaterialTaskService service;
    public MaterialTaskController(MaterialTaskService service) { this.service = service; }
    @PostMapping public Map<String,Object> create(@RequestBody MaterialTaskService.Upload body, Authentication a) {
        return service.create(a.getName(), body);
    }
    /** Binary upload; the server extracts the text so the stored material is always canonical. */
    @PostMapping("/upload") public Map<String,Object> upload(@RequestParam String title, @RequestParam String filename,
            @RequestParam String requestKey, @RequestBody byte[] bytes, Authentication a) {
        return service.createFromDocument(a.getName(), requestKey, title, filename, bytes);
    }
    @GetMapping public List<Map<String,Object>> list(Authentication a) { return service.list(a.getName()); }
    @GetMapping("/{id}") public Map<String,Object> get(@PathVariable String id, Authentication a) { return service.get(a.getName(), id); }
    @GetMapping("/{id}/review-report") public Map<String,Object> report(@PathVariable String id,Authentication a){return service.report(a.getName(),id);}
    @PutMapping("/{id}/draft") public Map<String,Object> draft(@PathVariable String id,
            @RequestBody MaterialTaskService.DraftUpdate body, Authentication a) { return service.draft(a.getName(), id, body); }
    @PostMapping("/{id}/verify") public Map<String,Object> verify(@PathVariable String id,
            @RequestBody MaterialTaskService.Version body, Authentication a) { return service.verify(a.getName(), id, body.version()); }
    @PostMapping("/{id}/submit") public Map<String,Object> submit(@PathVariable String id,
            @RequestBody MaterialTaskService.Submit body, Authentication a) { return service.submit(a.getName(), id, body); }
}
