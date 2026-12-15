package com.codexflow.configcenter.web;

import com.codexflow.configcenter.domain.JiraAccountService;
import jakarta.servlet.http.HttpServletRequest;
import java.util.Map;
import java.util.Set;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import tools.jackson.databind.JsonNode;

@RestController
@RequestMapping("/api/jira-accounts")
public class JiraAccountController {
  private final JiraAccountService accounts;

  public JiraAccountController(JiraAccountService accounts) {
    this.accounts = accounts;
  }

  @GetMapping
  public JsonNode list(@RequestParam(required = false) String groupId) {
    return accounts.list(groupId);
  }

  @PostMapping
  public JsonNode create(@RequestBody JsonNode body) {
    return accounts.save(null, body);
  }

  @PutMapping("/{id}")
  public JsonNode update(@PathVariable String id, @RequestBody JsonNode body) {
    return accounts.save(id, body);
  }

  @PostMapping("/{id}/test")
  public JsonNode test(@PathVariable String id, @RequestBody JsonNode body) {
    return accounts.test(id, body);
  }

  @PostMapping(value = "/{id}/reveal-token", consumes = "application/json")
  public ResponseEntity<?> revealToken(
      @PathVariable String id, @RequestBody JsonNode body, HttpServletRequest request) {
    String origin = request.getScheme() + "://" + request.getHeader("Host");
    if (!Set.of("127.0.0.1", "::1", "0:0:0:0:0:0:0:1").contains(request.getRemoteAddr())
        || !Set.of("127.0.0.1", "localhost", "[::1]", "::1").contains(request.getServerName())
        || !origin.equals(request.getHeader("Origin"))
        || request.getHeader("Forwarded") != null
        || request.getHeader("X-Forwarded-For") != null)
      return ResponseEntity.status(403)
          .body(Map.of("error", "请在配置中心本机通过 localhost 或回环地址查看 Token。"));
    return ResponseEntity.ok()
        .cacheControl(CacheControl.noStore())
        .body(accounts.revealToken(id, body));
  }

  @GetMapping("/{id}/options")
  public JsonNode options(
      @PathVariable String id,
      @RequestParam(defaultValue = "") String project,
      @RequestParam(defaultValue = "") String issueType,
      @RequestParam(defaultValue = "false") boolean refresh) {
    return accounts.options(id, project, issueType, refresh);
  }

  @DeleteMapping("/{id}")
  public JsonNode delete(@PathVariable String id, @RequestParam long version) {
    return accounts.delete(id, version);
  }
}
