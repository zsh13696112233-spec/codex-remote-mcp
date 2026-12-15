package com.codexflow.configcenter.domain;

import static org.mockito.Mockito.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

import com.codexflow.configcenter.client.GatewayClient;
import com.codexflow.configcenter.client.GatewayFailure;
import com.codexflow.configcenter.web.ApiExceptionHandler;
import com.codexflow.configcenter.web.JiraAccountController;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import tools.jackson.databind.ObjectMapper;

class JiraTokenViewTest {
  private final String id = UUID.randomUUID().toString();
  private final GatewayClient gateway = mock(GatewayClient.class);
  private final ObjectMapper mapper = new ObjectMapper();
  private final org.springframework.test.web.servlet.MockMvc mvc =
      MockMvcBuilders.standaloneSetup(
              new JiraAccountController(new JiraAccountService(gateway, null, null, mapper)))
          .setControllerAdvice(new ApiExceptionHandler(mapper))
          .build();

  private MockHttpServletRequestBuilder request(String host) {
    return post("http://" + host + "/api/jira-accounts/" + id + "/reveal-token")
        .header("Host", host)
        .contentType("application/json")
        .content("{\"version\":2}");
  }

  @Test
  void requiresDirectLoopbackAndMatchingOrigin() throws Exception {
    String host = "127.0.0.1:18091";
    mvc.perform(request(host)).andExpect(status().isForbidden());
    mvc.perform(request(host).header("Origin", "http://localhost:18091"))
        .andExpect(status().isForbidden());
    mvc.perform(request("example.org").header("Origin", "http://example.org"))
        .andExpect(status().isForbidden());
    mvc.perform(
            request(host).header("Origin", "http://" + host).header("X-Forwarded-For", "127.0.0.1"))
        .andExpect(status().isForbidden());
    mvc.perform(
            request(host)
                .header("Origin", "http://" + host)
                .with(
                    r -> {
                      r.setRemoteAddr("192.0.2.1");
                      return r;
                    }))
        .andExpect(status().isForbidden());
    verifyNoInteractions(gateway);
  }

  @Test
  void revealsOnlyTokenWithoutCacheAndSanitizesFailure() throws Exception {
    var body = mapper.createObjectNode().put("version", 2);
    when(gateway.revealJiraToken(id, body))
        .thenReturn(
            mapper.createObjectNode().put("token", "fixture-secret").put("other", "internal"))
        .thenThrow(new GatewayFailure(409, "fixture-secret"));
    String host = "localhost:18091";
    mvc.perform(request(host).header("Origin", "http://" + host))
        .andExpect(status().isOk())
        .andExpect(header().string("Cache-Control", "no-store"))
        .andExpect(jsonPath("$.token").value("fixture-secret"))
        .andExpect(jsonPath("$.other").doesNotExist());
    mvc.perform(request(host).header("Origin", "http://" + host))
        .andExpect(status().isConflict())
        .andExpect(jsonPath("$.error").value("账号已变化，请刷新后重试。"));
  }
}
