package main

import (
	"context"
	"go-stock/backend/data"
	"strings"
	"testing"
	"time"
)

func TestGatewayPreservesCheckedSecurityIdentity(t *testing.T) {
	rows := []data.KLineData{{Day: "2026-10-08 09:31", Open: "4.50", High: "4.51", Low: "4.49", Close: "4.50", Volume: "100", Amount: "450"}}
	raw := &data.KLineSourceResult{Data: &rows, Source: "tdx-mac"}
	packet := normalizedGatewayBars(raw, "1", time.Date(2026, 10, 8, 10, 0, 0, 0, shanghaiMarketTZ), "000692")
	identity := packet["identity_evidence"].(map[string]any)
	if identity["status"] != "provider_reply_checked" || identity["response_code"] != "000692" || identity["requested_market"] != uint8(0) {
		t.Fatalf("lost identity evidence: %+v", identity)
	}
	bar := packet["bars"].([]map[string]any)[0]
	if bar["identity_evidence"].(map[string]any)["response_code"] != "000692" {
		t.Fatal("archive bar has no checked security identity")
	}
	raw.Source = "sina"
	packet = normalizedGatewayBars(raw, "1", time.Now(), "000692")
	if packet["identity_evidence"].(map[string]any)["status"] != "request_only" {
		t.Fatal("fallback source was falsely assigned a verified provider echo")
	}
}

func TestGatewayQualifiedBarSymbols(t *testing.T) {
	for code, want := range map[string]bool{"000300.SH": true, "000300.SZ": true, "600000.SH": true, "300001.SZ": true,
		"000300": true, "000001.SH": false, "600000.SZ": false, "60000.SH": false, "000300.SH.extra": false} {
		if got := validGatewayBarCode(code); got != want {
			t.Errorf("code %q accepted = %t, want %t", code, got, want)
		}
	}
	rows := []data.KLineData{}
	raw := &data.KLineSourceResult{Data: &rows, Source: "eastmoney", ReplySecID: "1.000300"}
	for code, status := range map[string]string{"000300.SH": "provider_reply_checked", "000300": "request_only"} {
		packet := normalizedGatewayBars(raw, "1", time.Now(), code)
		identity := packet["identity_evidence"].(map[string]any)
		if identity["status"] != status {
			t.Errorf("same digits, different exchange: %s: %+v", code, identity)
		}
	}
}

func TestGatewayIndexPreviousCloseUsesSameDayAndExchange(t *testing.T) {
	now := time.Date(2026, 11, 23, 13, 36, 0, 0, shanghaiMarketTZ)
	qq := make([]string, 31)
	qq[2], qq[4], qq[30] = "000300", "3954.57", "20261123133502"
	qqReply := "v_sh000300=\"" + strings.Join(qq, "~") + "\";"
	sina := make([]string, 32)
	sina[2], sina[30], sina[31] = "3954.57", "2026-11-23", "13:35:03"
	sinaReply := "var hq_str_sh000300=\"" + strings.Join(sina, ",") + "\";"
	for _, test := range []struct{ qq, sina, want string }{
		{qqReply, "", "tencent"},
		{strings.Replace(qqReply, "v_sh", "v_sz", 1), sinaReply, "sina"},
		{strings.Replace(qqReply, "~000300~", "~000301~", 1), "", ""},
		{strings.Replace(qqReply, "20261123", "20261120", 1), strings.Replace(sinaReply, "sh000300", "sz000300", 1), ""},
		{strings.Replace(qqReply, "133502", "140000", 1), strings.Replace(sinaReply, "3954.57", "NaN", 1), ""},
	} {
		packet := map[string]any{}
		addCSI300PreviousClose(context.Background(), packet, now, func(_ context.Context, source string, symbols []string) (string, string, error) {
			if len(symbols) != 1 || symbols[0] != "sh000300" {
				t.Fatalf("unexpected symbols: %v", symbols)
			}
			if source == "tencent" {
				return test.qq, "", nil
			}
			return test.sina, "", nil
		})
		if test.want == "" {
			if _, ok := packet["previous_close"]; ok {
				t.Fatalf("invalid reference admitted: %+v", packet)
			}
		} else if packet["previous_close_source"] != test.want || packet["previous_close_date"] != "2026-11-23" || packet["previous_close"] != 3954.57 {
			t.Fatalf("wanted %s reference, got %+v", test.want, packet)
		}
	}
}
