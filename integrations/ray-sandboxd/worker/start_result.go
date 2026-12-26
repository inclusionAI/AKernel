// Copyright (c) 2026 Ant Group Corporation.
// SPDX-License-Identifier: Apache-2.0

package server

import (
	"context"
	"encoding/hex"
	"sync"

	lru "github.com/hashicorp/golang-lru/v2"
	pb "github.com/inclusionAI/sandboxd/api/runtime/v1"
	"github.com/inclusionAI/sandboxd/pkg/imagemanager/imageconfig"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

type rayStartKey struct{}

type rayStartAttempt struct {
	token             string
	preparationFailed bool
}

// Ray's guest always runs as 0:0. Reject other OCI users before launch,
// including names whose numeric identity depends on the image.
func rayImageProcessError(ctx context.Context, process *imageconfig.Process, resolveErr error) error {
	if resolveErr != nil || ctx.Value(rayStartKey{}) == nil {
		return resolveErr
	}
	if process != nil {
		switch process.User {
		case "", "0", "0:0":
			return nil
		}
	}
	return status.Error(codes.InvalidArgument, "Ray requires an OCI image with USER unset, 0 or 0:0")
}

// The overlay calls this only from explicit image/resource preparation error
// paths after ID reservation and before the runtime can create a guest.
func rayPreparationFailed(ctx context.Context) {
	if a, ok := ctx.Value(rayStartKey{}).(*rayStartAttempt); ok {
		a.preparationFailed = true
	}
}

// RayStartResults lets an original-node List confirm an otherwise ambiguous
// Start. A runtime error alone cannot prove that deleting the guest succeeded.
func RayStartResults() grpc.UnaryServerInterceptor {
	failed, err := lru.New[string, *rayStartAttempt](4096)
	if err != nil {
		panic(err)
	}
	var mu sync.Mutex
	type inFlight struct {
		count   int
		overlap bool
	}
	active := make(map[string]*inFlight)
	return func(ctx context.Context, req any, info *grpc.UnaryServerInfo, handle grpc.UnaryHandler) (any, error) {
		switch r := req.(type) {
		case *pb.StartRequest:
			id := r.SandboxID
			if id == "" {
				break
			}
			// Any reuse invalidates an old proof, even if the new caller has
			// no labels. An overlapping handler must not republish it later.
			a := &rayStartAttempt{token: r.Labels["ray-start-attempt"]}
			mu.Lock()
			failed.Remove(id)
			group := active[id]
			if group == nil {
				group = &inFlight{}
				active[id] = group
			} else {
				// Admission order can differ from RPC arrival order. No
				// overlapping caller can attest to the others' outcomes.
				group.overlap = true
			}
			group.count++
			mu.Unlock()

			if len(a.token) == 32 && r.Labels["ray-sandbox-owner"] != "" {
				if _, err := hex.DecodeString(a.token); err == nil {
					ctx = context.WithValue(ctx, rayStartKey{}, a)
				}
			}
			resp, err := handle(ctx, req)
			// Publish only after all of Start's deferred rollback work returns.
			mu.Lock()
			group.count--
			if group.count == 0 {
				delete(active, id)
				if !group.overlap && a.preparationFailed && err != nil && status.Code(err) != codes.AlreadyExists {
					failed.Add(id, a)
				}
			}
			mu.Unlock()
			return resp, err
		case *pb.ListSandboxesRequest:
			// Require the same completed attempt on both sides of the snapshot.
			before, ok := failed.Peek(r.ID)
			resp, err := handle(ctx, req)
			if ok && status.Code(err) == codes.NotFound {
				if after, _ := failed.Peek(r.ID); after == before {
					_ = grpc.SetTrailer(ctx, metadata.Pairs("sandboxd-preparation-failed-attempt", before.token))
				}
			}
			return resp, err
		}
		return handle(ctx, req)
	}
}
