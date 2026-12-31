// Copyright (c) 2026 Ant Group Corporation.
// SPDX-License-Identifier: Apache-2.0

package upgrade

import (
	"io"
	"os"
	"testing"

	"helm.sh/helm/v3/pkg/action"
	"helm.sh/helm/v3/pkg/chart/loader"
	"helm.sh/helm/v3/pkg/chartutil"
	"helm.sh/helm/v3/pkg/kube/fake"
	"helm.sh/helm/v3/pkg/releaseutil"
	"helm.sh/helm/v3/pkg/storage"
	"helm.sh/helm/v3/pkg/storage/driver"
	"helm.sh/helm/v3/pkg/strvals"
	apps "k8s.io/api/apps/v1"
	"sigs.k8s.io/yaml"
)

func checkPostgres(t *testing.T, manifest, memory string, upgraded bool) {
	t.Helper()
	for _, doc := range releaseutil.SplitManifests(manifest) {
		var sts apps.StatefulSet
		if err := yaml.Unmarshal([]byte(doc), &sts); err != nil {
			t.Fatal(err)
		}
		if sts.Kind != "StatefulSet" || sts.Name != "repro-postgres" {
			continue
		}
		pod := sts.Spec.Template.Spec
		if upgraded && (pod.TerminationGracePeriodSeconds == nil || *pod.TerminationGracePeriodSeconds != 30) {
			t.Error("expected a 30 second termination grace period")
		}
		for _, c := range pod.Containers {
			if c.Name == "postgres" {
				r := c.Resources
				if r.Requests.Cpu().String() != "250m" || r.Requests.Memory().String() != "256Mi" || r.Limits.Memory().String() != memory {
					t.Errorf("expected requests 250m/256Mi and limit %s, got %v", memory, r)
				}
				return
			}
		}
	}
	t.Fatal("missing postgres container in repro-postgres StatefulSet")
}

func TestJuiceFSUpgrade(t *testing.T) {
	for _, tc := range []struct{ name, overrides, memory string }{
		{"no-overrides", "", "1Gi"},
		{"pool-only", "juicefs.connectionPool.maxOpenConns=4,juicefs.connectionPool.maxIdleConns=4,juicefs.connectionPool.maxIdleTimeSeconds=30", "1Gi"},
		{"memory-only", "postgres.resources.limits.memory=8Gi", "8Gi"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &action.Configuration{
				KubeClient:   &fake.PrintingKubeClient{Out: io.Discard},
				Releases:     storage.Init(driver.NewMemory()),
				Capabilities: chartutil.DefaultCapabilities.Copy(),
				Log:          t.Logf,
			}
			old, err := loader.Load("old.tgz")
			if err != nil {
				t.Fatal(err)
			}
			install := action.NewInstall(cfg)
			install.ReleaseName, install.Namespace, install.DisableHooks = "repro", "storage-test", true
			values, err := strvals.Parse("ceph.storageClass=block,postgres.storageClass=test")
			if err != nil {
				t.Fatal(err)
			}
			prev, err := install.Run(old, values)
			if err != nil {
				t.Fatal(err)
			}
			checkPostgres(t, prev.Manifest, "1Gi", false)

			chart, err := loader.Load(os.Getenv("NEW_CHART"))
			if err != nil {
				t.Fatal(err)
			}
			upgrade := action.NewUpgrade(cfg)
			upgrade.Namespace, upgrade.DisableHooks, upgrade.ReuseValues = prev.Namespace, true, true
			overrides, err := strvals.Parse(tc.overrides)
			if err != nil {
				t.Fatal(err)
			}
			next, err := upgrade.Run(prev.Name, chart, overrides)
			if err != nil {
				t.Fatal(err)
			}
			checkPostgres(t, next.Manifest, tc.memory, true)
		})
	}
}
