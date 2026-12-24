package com.codexflow.configcenter.web;

import com.codexflow.configcenter.client.GatewayClient;
import com.codexflow.configcenter.domain.GroupService;
import jakarta.servlet.http.HttpServletRequest;
import java.net.InetAddress;
import java.net.UnknownHostException;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;
import tools.jackson.databind.JsonNode;

@RestController
@RequestMapping("/api/project-profiles")
public class ProjectProfileController {
  private final GatewayClient gateway;

  public ProjectProfileController(GatewayClient gateway) {
    this.gateway = gateway;
  }

  @GetMapping
  public JsonNode list(@RequestParam String groupId) {
    GroupService.validateId(groupId);
    return gateway.get("/project-profiles?groupId=" + groupId);
  }

  @GetMapping("/{id}")
  public JsonNode detail(@PathVariable String id) {
    GroupService.validateId(id);
    return gateway.get("/project-profiles/" + id);
  }

  @PostMapping
  public JsonNode create(@RequestBody JsonNode body) {
    return gateway.post("/project-profiles", body);
  }

  @PostMapping("/{id}/edit-token")
  public ResponseEntity<JsonNode> editToken(
      @PathVariable String id, @RequestBody JsonNode body, HttpServletRequest request)
      throws UnknownHostException {
    InetAddress peer = InetAddress.getByName(request.getRemoteAddr());
    byte[] bytes = peer.getAddress();
    boolean privateIpv6 = bytes.length == 16 && (bytes[0] & 0xfe) == 0xfc;
    if (!peer.isLoopbackAddress() && !peer.isSiteLocalAddress() && !privateIpv6) {
      return ResponseEntity.status(403).build();
    }
    GroupService.validateId(id);
    GroupService.validateId(body.path("groupId").asText());
    return ResponseEntity.ok()
        .cacheControl(CacheControl.noStore())
        .body(gateway.post("/project-profiles/" + id + "/edit-token", body));
  }

  @PutMapping("/{id}")
  public JsonNode update(@PathVariable String id, @RequestBody JsonNode body) {
    GroupService.validateId(id);
    return gateway.put("/project-profiles/" + id, body);
  }
}
